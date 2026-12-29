"""Cliente mínimo de la API de Kapso para enviar mensajes de WhatsApp.

Kapso expone un proxy de la Cloud API de Meta, así que los payloads son los
mismos de Meta (messaging_product/to/type). Auth por header X-API-Key.
Docs: https://docs.kapso.ai/
"""

import logging
import re
import time

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

MESSAGES_URL = "https://api.kapso.ai/meta/whatsapp/v24.0/{phone_number_id}/messages"
PLATFORM_MESSAGES_URL = "https://api.kapso.ai/platform/v1/whatsapp/messages"

# WhatsApp corta los mensajes de texto en 4096 caracteres
MAX_TEXT_LEN = 4000

MAX_RETRIES = 2
RETRY_BACKOFF_SECONDS = 2

# Ventana para dar por "de esta conversación" un mensaje que no nos llegó
UNDELIVERED_LOOKBACK_MINUTES = 60

# Business-scoped user ID de Meta ("CO.2430294670795328", "US.ENT.5068…"): la
# identidad del cliente cuando WhatsApp omite su número (nombres de usuario,
# desde 2026). Se envía en "recipient"; en "to" Meta responde 131026.
BSUID_RE = re.compile(r"^[A-Z]{2}\.[A-Za-z0-9.]+$")


def is_bsuid(value):
    """True si `value` es un business-scoped user ID y no un teléfono."""
    return bool(BSUID_RE.match(str(value or "")))


def destination(to):
    """Campo de destinatario del payload: teléfono en "to", BSUID en "recipient"."""
    return {"recipient": to} if is_bsuid(to) else {"to": to}


def _recipient_of(payload):
    return payload.get("to") or payload.get("recipient") or ""


def _record_sent(data, to_phone, body="", fallback=False):
    """Guarda el wamid de un mensaje enviado por el sistema.

    Los eventos whatsapp.message.sent cuyo id no esté registrado se tratan
    como intervención humana (worker._handle_outbound), así que aquí debe
    quedar TODO lo que envía el backend (agente y notificaciones). El texto se
    guarda aparte (ChatMessage) para poder resolver las respuestas citadas.
    """
    try:
        wamid = ((data or {}).get("messages") or [{}])[0].get("id")
        if wamid:
            from apps.whatsapp.models import ChatMessage, SentMessage

            # is_fallback va en la misma escritura: si se marcara después,
            # el rechazo del reenvío podría llegar antes y provocar otro.
            SentMessage.objects.get_or_create(
                wamid=wamid[:128],
                defaults={"to_phone": str(to_phone or "")[:30], "is_fallback": fallback},
            )
            ChatMessage.remember(
                wamid,
                str(to_phone or ""),
                ChatMessage.Direction.OUTBOUND,
                body,
                author=ChatMessage.Author.AGENT,
            )
    except Exception:
        logger.exception("No se pudo registrar el wamid del mensaje enviado")


def _archive_body(payload):
    """Cómo queda en el archivo (ChatMessage) un mensaje que mandamos.

    Antes solo se guardaba el texto, y el chat que lee el equipo en el panel
    quedaba con huecos donde Frosty había mandado un sticker, una foto o los
    botones. Las reacciones no van: no son un mensaje del chat.
    """
    kind = payload.get("type")
    if kind == "text":
        return (payload.get("text") or {}).get("body", "")
    if kind == "interactive":
        interactive = payload.get("interactive") or {}
        body = (interactive.get("body") or {}).get("text", "")
        titles = [
            (b.get("reply") or {}).get("title", "")
            for b in (interactive.get("action") or {}).get("buttons") or []
        ]
        titles = [t for t in titles if t]
        return f"{body}\n[Botones: {' · '.join(titles)}]" if titles else body
    if kind == "sticker":
        return "[Sticker]"
    if kind == "image":
        caption = (payload.get("image") or {}).get("caption", "")
        return f"[Foto] {caption}".strip()
    if kind == "template":
        return f"[Plantilla {(payload.get('template') or {}).get('name', '')}]"
    return ""


def recent_undelivered(phone, within_minutes=UNDELIVERED_LOOKBACK_MINUTES, limit=5):
    """Mensajes recientes del cliente que WhatsApp no nos pudo entregar.

    Llegan como tipo "unsupported" (error 131060, "This message is
    unavailable"): el contenido nunca sale del teléfono del cliente, pasa sobre
    todo con dispositivos vinculados y con números en coexistencia (app de
    WhatsApp Business + Cloud API). Kapso los guarda en la conversación pero NO
    los reenvía por webhook —su lista de tipos no los incluye—, así que la única
    forma de enterarse de que el cliente intentó mandar algo es preguntar.

    Devuelve los timestamps epoch (más reciente primero); [] ante cualquier
    fallo: esto solo informa al agente, nunca puede tumbar un turno.
    """
    if not settings.KAPSO_API_KEY or not phone:
        return []
    identity = "business_scoped_user_id" if is_bsuid(phone) else "phone_number"
    try:
        response = requests.get(
            PLATFORM_MESSAGES_URL,
            params={
                identity: phone,
                "direction": "inbound",
                "message_type": "unsupported",
                "limit": limit,
            },
            headers={"X-API-Key": settings.KAPSO_API_KEY},
            timeout=8,
        )
        if response.status_code >= 300:
            logger.warning(
                "Kapso devolvió %s consultando los mensajes no entregados de %s",
                response.status_code,
                phone,
            )
            return []
        messages = (response.json() or {}).get("data") or []
    except (requests.RequestException, ValueError):
        logger.exception("No se pudieron consultar los mensajes no entregados de %s", phone)
        return []

    cutoff = time.time() - within_minutes * 60
    stamps = []
    for message in messages:
        try:
            stamp = int(message.get("timestamp"))
        except (TypeError, ValueError):
            continue
        if stamp >= cutoff:
            stamps.append(stamp)
    return sorted(stamps, reverse=True)


def _post_message(phone_number_id, payload, fallback=False):
    """Envía un payload a la API de mensajes con reintentos ante 429/5xx."""
    if getattr(settings, "TESTING", False):
        # Un test que cambia el estado de un pedido dispara la notificación de
        # verdad, y el .env local tiene las credenciales buenas: al cliente le
        # llega el WhatsApp. La única salida del módulo pasa por aquí.
        logger.debug("Envío omitido: la suite no manda mensajes reales")
        return None
    if not settings.KAPSO_API_KEY:
        logger.warning("KAPSO_API_KEY no configurada; mensaje descartado: %s", payload.get("type"))
        return None

    url = MESSAGES_URL.format(phone_number_id=phone_number_id)
    headers = {
        "X-API-Key": settings.KAPSO_API_KEY,
        "Content-Type": "application/json",
    }

    last_error = None
    for attempt in range(1 + MAX_RETRIES):
        try:
            response = requests.post(url, json=payload, headers=headers, timeout=15)
            if response.status_code < 300:
                data = response.json()
                if _recipient_of(payload):
                    _record_sent(data, _recipient_of(payload), _archive_body(payload), fallback)
                return data
            last_error = f"HTTP {response.status_code}: {response.text[:300]}"
            # Solo reintenta errores transitorios
            if response.status_code not in (429, 500, 502, 503, 504):
                break
        except requests.RequestException as exc:
            last_error = str(exc)
        time.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))

    logger.error(
        "Fallo enviando WhatsApp a %s vía %s: %s", _recipient_of(payload), phone_number_id, last_error
    )
    return None


def _split_text(body):
    """Divide un texto largo en partes que WhatsApp acepte, cortando por líneas."""
    if len(body) <= MAX_TEXT_LEN:
        return [body]
    parts, current = [], ""
    for line in body.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > MAX_TEXT_LEN:
            if current:
                parts.append(current)
            current = line[:MAX_TEXT_LEN]
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def send_text(phone_number_id, to, body, fallback=False):
    """Envía un mensaje de texto (dividido si supera el límite de WhatsApp).

    `to` es el teléfono del cliente o su BSUID (ver destination). `fallback`
    marca el envío como reenvío de un mensaje rechazado (ver rechazos.py).
    """
    results = []
    for part in _split_text(body):
        results.append(
            _post_message(
                phone_number_id,
                {
                    "messaging_product": "whatsapp",
                    **destination(to),
                    "type": "text",
                    "text": {"body": part},
                },
                fallback,
            )
        )
    return results[-1] if results else None


def send_template(phone_number_id, to, name, language, params, fallback=False):
    """Envía una plantilla aprobada por Meta con variables de texto en el cuerpo.

    Es lo único que llega fuera de la ventana de 24 h. Las variables no
    pueden llevar saltos de línea, tabs ni más de cuatro espacios seguidos:
    Meta rechaza el envío entero (error 132018), así que se aplanan aquí.
    """
    clean = [" ".join(str(p).split()) or "-" for p in params]
    return _post_message(
        phone_number_id,
        {
            "messaging_product": "whatsapp",
            **destination(to),
            "type": "template",
            "template": {
                "name": name,
                "language": {"code": language},
                "components": [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": p} for p in clean],
                    }
                ],
            },
        },
        fallback,
    )


def send_typing_indicator(phone_number_id, message_id):
    """Marca el mensaje como leído y muestra 'escribiendo…'.

    El indicador dura ~25 s o hasta que se envíe la respuesta.
    """
    return _post_message(
        phone_number_id,
        {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
            "typing_indicator": {"type": "text"},
        },
    )


def send_buttons(phone_number_id, to, body, buttons):
    """Envía un mensaje con botones de respuesta rápida.

    buttons: lista de tuplas (id, titulo). WhatsApp admite máximo 3 y
    títulos de hasta 20 caracteres.
    """
    payload = {
        "messaging_product": "whatsapp",
        **destination(to),
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body[:1024]},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": btn_id, "title": title[:20]}}
                    for btn_id, title in buttons[:3]
                ]
            },
        },
    }
    return _post_message(phone_number_id, payload)


def send_sticker(phone_number_id, to, link):
    """Envía un sticker desde una URL pública (WebP; ver stickers.normalize)."""
    return _post_message(
        phone_number_id,
        {
            "messaging_product": "whatsapp",
            **destination(to),
            "type": "sticker",
            "sticker": {"link": link},
        },
    )


def send_image(phone_number_id, to, link, caption=""):
    """Envía una imagen desde una URL pública, con pie de foto opcional."""
    image = {"link": link}
    if caption:
        image["caption"] = caption[:1024]
    return _post_message(
        phone_number_id,
        {
            "messaging_product": "whatsapp",
            **destination(to),
            "type": "image",
            "image": image,
        },
    )


def send_reaction(phone_number_id, to, message_id, emoji):
    """Reacciona con un emoji a un mensaje del cliente.

    No genera un mensaje nuevo en el chat (ni notificación aparte), así que no
    se registra en SentMessage: un evento saliente sin wamid propio no puede
    confundirse con una intervención humana.
    """
    return _post_message(
        phone_number_id,
        {
            "messaging_product": "whatsapp",
            **destination(to),
            "type": "reaction",
            "reaction": {"message_id": message_id, "emoji": emoji},
        },
    )
