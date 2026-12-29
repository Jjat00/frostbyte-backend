"""Procesamiento en background de los webhooks de Kapso.

El webhook debe responder 200 en menos de 10 segundos, así que el turno del
agente (que llama al LLM) corre en un ThreadPoolExecutor in-process.

Los mensajes NO se responden uno a uno: cada contacto tiene una cola y un solo
loop que espera a que deje de escribir (ventana deslizante) antes de llamar al
agente, de modo que "Hola" + "quiero pedir" sean UN turno y UNA respuesta. Si
el cliente escribe mientras el agente ya está generando, esa respuesta se
descarta (nació incompleta) y se rehace con todo junto; salvo que el turno ya
haya tocado la base de datos, en cuyo caso se envía y lo nuevo va al siguiente.
El buffering de Kapso hace lo mismo aguas arriba, pero su ventana termina al
entregar el webhook: no cubre al cliente que escribe con el agente pensando.
"""

import logging
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from apps.whatsapp.canal import kapso
from apps.whatsapp.canal import media as wa_media
from apps.whatsapp.agente.clientes import missing
from apps.whatsapp.canal import rechazos
from apps.whatsapp.canal import stickers
from apps.whatsapp.models import (
    AgentSettings,
    ChatMessage,
    SentMessage,
    StickerDraft,
    WebhookEvent,
    WhatsAppContact,
)
from apps.whatsapp.agente.clientes.tools import normalize_phone

logger = logging.getLogger(__name__)

# Dos pools separados a propósito: los turnos pasan la mayor parte del tiempo
# esperando (ventana deslizante + LLM), así que no pueden robarle los hilos al
# procesado de webhooks o los mensajes nuevos no llegarían a encolarse nunca
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wa-hook")
_turn_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wa-agent")
_locks = defaultdict(threading.Lock)
_locks_guard = threading.Lock()

# Cola de mensajes por contacto: {phone: {messages, event_ids, phone_number_id,
# first, last, aborts}}. _active marca los teléfonos con loop vivo.
_pending = {}
_pending_guard = threading.Lock()
_active = set()

# Tope de respuestas descartadas seguidas: con un cliente que escribe sin parar
# hay que contestar en algún momento aunque llegue otro mensaje justo después
MAX_ABORTS = 2

# Pausa entre los mensajes de un mismo turno (dos textos, o el texto y el
# sticker que lo remata). Sin ella llegan pegados en el mismo segundo y se leen
# como una ráfaga de bot; con ella se leen como alguien que sigue escribiendo.
MESSAGE_GAP_SECONDS = 0.9

# Cuánto puede tardar un saliente en llegarnos y seguir siendo "acaba de
# pasar". Kapso entrega en 6-9 s y se le han visto 3 min de retraso, pero
# también reenvía mensajes VIEJOS cuando cambian de estado: abrir la
# conversación en la app de WhatsApp Business los marca como leídos y el
# webhook llega con el texto original. Uno de hace 11 días pausó al agente
# justo antes de que Natalia escribiera (13/09), y la atendió una persona.
OUTBOUND_FRESH_WINDOW = timedelta(minutes=10)

# Tope del archivo que el dueño manda para volver sticker. Un video de sticker
# es un bucle de segundos; lo que pase de aquí no iba a caber igual.
MAX_DRAFT_BYTES = 8 * 1024 * 1024

# Cuánto espera un archivo a que le pongan nombre antes de darse por olvidado
DRAFT_TTL = timedelta(hours=6)


def _phone_lock(phone):
    with _locks_guard:
        return _locks[phone]


def _iter_entries(payload):
    """Normaliza el sobre del webhook de Kapso a una lista de entries.

    Con message buffering Kapso manda lotes: {"type": "...", "batch": true,
    "data": [{message, conversation, phone_number_id}, ...]}. Sin lote puede
    venir el entry directo en el payload o en data como dict.
    """
    data = payload.get("data")
    if isinstance(data, list):
        return [entry for entry in data if isinstance(entry, dict)]
    if isinstance(data, dict):
        return [data]
    return [payload]


def extract_inbound_messages(payload):
    """Extrae los mensajes entrantes procesables de un webhook de Kapso.

    Devuelve una lista (en orden) de dicts con phone, wa_user_id,
    contact_name, text y phone_number_id; vacía si el evento no trae mensajes
    entrantes útiles (estados de entrega, salientes, etc.).
    """
    results = []
    for entry in _iter_entries(payload):
        message = entry.get("message")
        if not isinstance(message, dict) or not message:
            continue
        kapso_meta = message.get("kapso") or {}
        if kapso_meta.get("direction") == "outbound":
            continue

        conversation = entry.get("conversation") or {}
        phone = normalize_phone(
            message.get("from")
            or kapso_meta.get("from_phone")
            or conversation.get("phone_number")
        )
        wa_user_id = (
            message.get("from_user_id")
            or kapso_meta.get("from_user_id")
            or conversation.get("business_scoped_user_id")
            or ""
        )
        phone_number_id = str(
            entry.get("phone_number_id")
            or payload.get("phone_number_id")
            or conversation.get("phone_number_id")
            or ""
        )
        if not phone and not wa_user_id:
            continue

        msg_type = message.get("type")
        text = ""
        media = None  # audio/imagen a resolver después (descarga + OpenAI)
        location_coords = None  # lat/lng compartidos, se guardan en el contacto
        if msg_type == "text":
            text = (message.get("text") or {}).get("body", "")
        elif msg_type == "interactive":
            interactive = message.get("interactive") or {}
            reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
            text = reply.get("title") or reply.get("id") or ""
        elif msg_type == "location":
            location = message.get("location") or {}
            text = (
                "[El cliente compartió su ubicación por WhatsApp: "
                f"nombre: {location.get('name') or 'N/A'}, dirección: {location.get('address') or 'N/A'}. "
                "Ya quedó registrada: verifícala con verificar_cobertura.]"
            )
            try:
                location_coords = {
                    "lat": float(location["latitude"]),
                    "lng": float(location["longitude"]),
                    # Cómo llamarla después. Sin esto, al cliente que vuelve
                    # solo se le puede ofrecer "la misma ubicación de la última
                    # vez"; con esto, "¿a Mundo Fotográfico otra vez?".
                    "label": " · ".join(
                        parte
                        for parte in (location.get("name"), location.get("address"))
                        if (parte or "").strip()
                    )[:200],
                }
            except (KeyError, TypeError, ValueError):
                location_coords = None
        elif msg_type == "image":
            image = message.get("image") or {}
            caption = image.get("caption", "")
            if image.get("id"):
                media = {"kind": "image", "media_id": image["id"], "caption": caption}
            # Texto de respaldo si la descarga o la visión fallan
            text = (
                "[El cliente envió una imagen que no se pudo procesar"
                + (f'; escribió: "{caption}"' if caption else "")
                + ". Si esperabas un comprobante de pago, dile que el equipo lo verificará.]"
            )
        elif msg_type == "audio":
            audio = message.get("audio") or {}
            if audio.get("id"):
                media = {"kind": "audio", "media_id": audio["id"]}
            text = (
                "[El cliente envió una nota de voz que no se pudo transcribir. "
                "Pídele amablemente que lo escriba.]"
            )
        elif msg_type == "sticker":
            # Un sticker es un gesto, no un mensaje: se intenta leer (ver
            # _resolve_media) y, si no se entiende, el turno no llega a
            # correr. Este texto es solo lo que ve el equipo en el panel.
            payload_media = message.get(msg_type) or {}
            if payload_media.get("id"):
                media = {"kind": "sticker", "media_id": payload_media["id"], "caption": ""}
            text = "[El cliente envió un sticker]"
        elif msg_type == "video":
            # Se descarga solo para el dueño (ver _resolve_media): es la
            # materia prima de sus stickers. Para un cliente sigue siendo algo
            # que el agente no puede ver.
            payload_media = message.get(msg_type) or {}
            caption = payload_media.get("caption", "")
            if payload_media.get("id"):
                media = {"kind": "video", "media_id": payload_media["id"], "caption": caption}
            text = (
                "[El cliente envió un video que no puedes ver"
                + (f'; escribió: "{caption}"' if caption else "")
                + ". Si esperabas un comprobante de pago, dile que el equipo lo verificará.]"
            )
        elif msg_type == "document":
            caption = (message.get("document") or {}).get("caption", "")
            text = (
                "[El cliente envió un documento que no puedes ver"
                + (f'; escribió: "{caption}"' if caption else "")
                + ". Si esperabas un comprobante de pago, dile que el equipo lo verificará.]"
            )
        elif msg_type == "unsupported":
            # WhatsApp entregó el sobre vacío (error 131060): el contenido no
            # salió del teléfono del cliente. Hoy Kapso no reenvía estos
            # mensajes por webhook, pero si algún día lo hace no hay que
            # tratarlos como silencio del cliente
            text = (
                "[El cliente envió algo que WhatsApp no nos pudo entregar y no sabes qué "
                "era. Si estabas esperando su ubicación, NO le digas que no la ha "
                "compartido: dile que no te llegó y pídele que la reenvíe desde el celular.]"
            )
        else:
            text = kapso_meta.get("content") or ""

        if not text.strip() and not media:
            continue
        results.append(
            {
                "phone": phone,
                "wa_user_id": wa_user_id,
                "username": (
                    message.get("username") or conversation.get("username") or ""
                ),
                "contact_name": (conversation.get("contact_name") or "").strip(),
                "text": text.strip(),
                "media": media,
                "location": location_coords,
                "phone_number_id": phone_number_id,
                "message_id": message.get("id") or "",
                # Mensaje citado al responder deslizando (WhatsApp solo manda el id)
                "quoted_wamid": (message.get("context") or {}).get("id") or "",
            }
        )
    return results


def _epoch(value):
    """El timestamp de WhatsApp (segundos epoch) como datetime; None si no viene."""
    try:
        return datetime.fromtimestamp(int(value), dt_timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def extract_outbound_messages(payload):
    """Extrae los mensajes salientes (whatsapp.message.sent) de un webhook.

    Devuelve dicts con phone (el cliente destinatario; vacío si WhatsApp omite
    su número), wa_user_id (su BSUID), wamid, origin (cloud_api | business_app
    | history_sync), text y phone_number_id; vacía si el evento no trae
    salientes.
    """
    event_type = str(
        payload.get("event_type") or payload.get("event") or payload.get("type") or ""
    )
    results = []
    for entry in _iter_entries(payload):
        message = entry.get("message")
        if not isinstance(message, dict) or not message:
            continue
        kapso_meta = message.get("kapso") or {}
        direction = kapso_meta.get("direction")
        if direction != "outbound" and not event_type.endswith("message.sent"):
            continue
        if direction and direction != "outbound":
            continue

        conversation = entry.get("conversation") or {}
        phone = normalize_phone(
            message.get("to")
            or kapso_meta.get("to_phone")
            or conversation.get("phone_number")
        )
        wa_user_id = (
            message.get("to_user_id")
            or kapso_meta.get("to_user_id")
            or conversation.get("business_scoped_user_id")
            or ""
        )
        msg_type = message.get("type")
        if msg_type == "text":
            text = (message.get("text") or {}).get("body", "")
        else:
            text = kapso_meta.get("content") or ""
        if not text.strip() and msg_type:
            text = f"[El equipo le envió un(a) {msg_type} al cliente]"
        results.append(
            {
                "phone": phone,
                "wa_user_id": wa_user_id,
                "wamid": message.get("id") or "",
                "origin": kapso_meta.get("origin") or "",
                "sent_at": _epoch(message.get("timestamp")),
                "text": text.strip(),
                "phone_number_id": str(
                    entry.get("phone_number_id")
                    or payload.get("phone_number_id")
                    or conversation.get("phone_number_id")
                    or ""
                ),
            }
        )
    return results


def _keep_sticker_draft(contact, media, phone_number_id):
    """Guarda el archivo que el dueño mandó, para poder volverlo sticker.

    Se descarga aquí y no en la tool porque el download_url de Kapso caduca a
    los pocos minutos: cuando el agente decida guardarlo, el enlace ya no
    serviría. Nunca tumba el turno: no poder guardar un sticker no puede costar
    el mensaje que venía con él.
    """
    try:
        content, mime = wa_media.download_media(media["media_id"], phone_number_id)
    except Exception:
        logger.exception("No se pudo descargar el archivo del dueño %s", media.get("media_id"))
        return None
    if not content or len(content) > MAX_DRAFT_BYTES:
        logger.warning("Archivo del dueño descartado: %s bytes", len(content or b""))
        return None
    try:
        StickerDraft.keep(contact, media["kind"], content, mime)
    except Exception:
        logger.exception("No se pudo guardar el archivo pendiente del dueño")
        return None
    return mime


def _resolve_media(msg, phone_number_id, contact=None):
    """Convierte el media de un mensaje en texto para el agente.

    Audios -> transcripción; imágenes -> descripción (con extracción de datos
    si es un comprobante); stickers -> el gesto que hacen. Si algo falla se usa
    el texto de respaldo, salvo con los stickers: ahí se devuelve "" y el
    mensaje no llega al agente (ver _run_turn). Un sticker que no se pudo leer
    no es una pregunta sin responder, es un gesto que no vimos, y contestarle
    "¿me lo repites?" a un sticker es lo que delata que no hay nadie del otro
    lado.

    Cuando escribe el dueño, lo que manda es además la materia prima de sus
    stickers: se guarda el archivo entero antes de describirlo.
    """
    media = msg.get("media")
    if not media:
        return msg["text"]

    config = AgentSettings.load()
    is_owner = contact is not None and config.is_owner(contact.phone)
    keeps_books = contact is not None and config.can_keep_books(contact.phone)
    # Callarse es la respuesta correcta ante el gesto de un cliente que no se
    # pudo leer, pero no ante el del dueño: él está configurando al agente y
    # espera que le conteste.
    silencio = "" if (media["kind"] == "sticker" and not is_owner) else msg["text"]
    if is_owner and media["kind"] in ("image", "sticker", "video") and phone_number_id:
        if _keep_sticker_draft(contact, media, phone_number_id):
            caption = media.get("caption") or ""
            if media["kind"] != "image":
                # Un sticker o un video no se describen: no hay nada que leerle
                # al dueño que él no esté viendo, y la visión cuesta
                etiqueta = "un sticker" if media["kind"] == "sticker" else "un video"
                text = f"[Te mandó {etiqueta}, listo para volverlo sticker.]"
                return f'{text}\nJunto a él escribió: "{caption}"' if caption else text

    if not phone_number_id or not settings.OPENAI_API_KEY:
        return silencio
    try:
        if media["kind"] == "audio":
            transcript = wa_media.transcribe_audio(media["media_id"], phone_number_id)
            if transcript:
                return f'[Nota de voz del cliente, transcrita]: "{transcript}"'
        elif media["kind"] == "image":
            description = wa_media.describe_image(
                media["media_id"], phone_number_id, bookkeeping=keeps_books
            )
            if description:
                quien = "Te mandó" if keeps_books else "El cliente envió"
                text = f"[{quien} una imagen. Contenido: {description}]"
                if media.get("caption"):
                    text += f'\nJunto a la imagen escribió: "{media["caption"]}"'
                return text
        elif media["kind"] == "sticker":
            gesto = wa_media.describe_sticker(media["media_id"], phone_number_id)
            if gesto:
                return (
                    f"[El cliente te mandó un sticker: {gesto} Es un gesto, no una pregunta: "
                    "devuélveselo con otro sticker o con una línea corta, y si no hace falta "
                    "nada, responde solo la marca de silencio de la regla 11.]"
                )
    except Exception:
        logger.exception("No se pudo procesar el media %s", media.get("media_id"))
    return silencio


def _quote_prefix(quoted_wamid):
    """Aviso de a qué mensaje está respondiendo el cliente, si citó alguno.

    WhatsApp manda solo el id del mensaje citado, así que el texto sale de lo
    que guardamos en ChatMessage. Si no está (cita muy vieja) igual se avisa
    que hay una cita: mejor que el agente sepa que "ese" apunta a algo.
    """
    if not quoted_wamid:
        return ""
    quoted = ChatMessage.objects.filter(wamid=quoted_wamid[:128]).first()
    if not quoted:
        return "[El cliente responde citando un mensaje anterior que no tienes a la vista]\n"
    body = " ".join(quoted.body.split())[:200]
    autor = (
        "este mensaje tuyo"
        if quoted.direction == ChatMessage.Direction.OUTBOUND
        else "su propio mensaje"
    )
    return f'[El cliente responde citando {autor}: "{body}"]\n'


def _message_text(msg, phone_number_id, contact=None):
    """Texto que lee el agente: media ya resuelta y la cita al frente.

    Vacío cuando el mensaje era solo un gesto que no se pudo leer: entonces no
    hay nada que darle al agente.
    """
    resolved = _resolve_media(msg, phone_number_id, contact)
    if not resolved:
        return ""
    if msg.get("media") and resolved != msg["text"]:
        # lo que el agente leyó vale más que el texto de respaldo
        ChatMessage.enrich(msg.get("message_id") or msg.get("wamid"), resolved)
    return _quote_prefix(msg.get("quoted_wamid")) + resolved


def _batch_text(messages, phone_number_id, contact=None):
    """Todo lo que dijo el cliente en la ráfaga, listo para el agente.

    Los mensajes que no dejaron texto (un sticker ilegible) se caen aquí: si
    se cuelan, el agente recibe renglones en blanco y responde a la nada.
    """
    parts = [_message_text(m, phone_number_id, contact) for m in messages]
    return "\n".join(part for part in parts if part.strip())


# Lo que queda en la memoria de la conversación cuando llegó un sticker que no
# se pudo leer: sin esto el hilo se salta que el cliente dijo algo.
UNSEEN_STICKER = (
    "[El cliente te mandó un sticker. No lo pudiste ver y no le respondiste; "
    "no se lo menciones.]"
)


def _remember_unseen(contact, phone):
    """Deja constancia en el hilo del sticker que no se pudo leer."""
    from apps.whatsapp.agente.turno import record_messages

    try:
        with _phone_lock(phone):
            record_messages(contact, [("user", UNSEEN_STICKER)])
    except Exception:
        logger.exception("No se pudo anotar el sticker ilegible de %s", phone)


def _keep_typing(phone_number_id, message_id, stop_event, max_renewals=6):
    """Muestra 'escribiendo…' desde que llega el mensaje hasta la respuesta.

    Cubre también la espera de la ventana deslizante (si no, el cliente vería
    el chat muerto varios segundos). El indicador de WhatsApp expira a los
    ~25 s, así que se renueva hasta max_renewals veces o hasta que stop_event
    se active (respuesta enviada).
    """
    for _ in range(max_renewals):
        kapso.send_typing_indicator(phone_number_id, message_id)
        if stop_event.wait(20):
            return


def enqueue_event(event_id):
    """Encola el procesamiento de un WebhookEvent ya persistido."""
    _executor.submit(_process_event_safe, event_id)


def _enqueue_turn(contact, messages, phone_number_id, event_id):
    """Acumula mensajes del cliente y arranca su loop si no estaba vivo."""
    now = time.monotonic()
    with _pending_guard:
        slot = _pending.setdefault(
            contact.phone,
            {
                "messages": [],
                "event_ids": set(),
                "phone_number_id": "",
                "first": now,
                "aborts": 0,
            },
        )
        slot["messages"].extend(messages)
        slot["event_ids"].add(event_id)
        slot["last"] = now
        if phone_number_id:
            slot["phone_number_id"] = phone_number_id
        start = contact.phone not in _active
        if start:
            _active.add(contact.phone)
    if start:
        _turn_executor.submit(_turn_loop_safe, contact.phone)


def _wait_and_drain(phone):
    """Espera a que el cliente pare de escribir y devuelve todo lo acumulado.

    Ventana deslizante: cada mensaje nuevo reinicia la cuenta, con un tope duro
    desde el primero para que quien escribe sin parar no se quede sin
    respuesta. Devuelve None cuando ya no queda nada (fin del loop).
    """
    wait = settings.WHATSAPP_BATCH_WAIT_SECONDS
    max_wait = settings.WHATSAPP_BATCH_MAX_WAIT_SECONDS
    while True:
        with _pending_guard:
            slot = _pending.get(phone)
            if not slot or not slot["messages"]:
                _pending.pop(phone, None)
                _active.discard(phone)
                return None
            target = min(slot["last"] + wait, slot["first"] + max_wait)
            now = time.monotonic()
            if now >= target:
                return _pending.pop(phone)
        time.sleep(min(target - now, 0.5))


def turno_vivo(phone):
    """True si ese contacto ya tiene mensajes en cola o un turno corriendo.

    Lo consulta el vigía (watchdog.py) antes de rescatar a nadie: si el flujo
    normal ya lo está atendiendo, meterse sería contestar dos veces.
    """
    with _pending_guard:
        return phone in _active or phone in _pending


def _has_pending(phone):
    with _pending_guard:
        slot = _pending.get(phone)
        return bool(slot and slot["messages"])


def _requeue(phone, batch):
    """Devuelve a la cola un lote cuyo turno se descartó, sin perder el orden."""
    with _pending_guard:
        slot = _pending.get(phone)
        if slot is None:
            slot = dict(batch)
            slot["aborts"] = batch.get("aborts", 0) + 1
            _pending[phone] = slot
            return
        slot["messages"] = batch["messages"] + slot["messages"]
        slot["event_ids"] |= batch["event_ids"]
        slot["phone_number_id"] = slot["phone_number_id"] or batch["phone_number_id"]
        slot["first"] = min(slot["first"], batch["first"])
        slot["aborts"] = max(slot.get("aborts", 0), batch.get("aborts", 0)) + 1


def _start_typing(phone, stop_event):
    """Arranca el 'escribiendo…' para lo que ya hay en la cola de este contacto."""
    with _pending_guard:
        slot = _pending.get(phone)
        if not slot or not slot["messages"]:
            return
        phone_number_id = slot["phone_number_id"]
        message_id = next(
            (m["message_id"] for m in reversed(slot["messages"]) if m["message_id"]), ""
        )
    if phone_number_id and message_id:
        threading.Thread(
            target=_keep_typing,
            args=(phone_number_id, message_id, stop_event),
            daemon=True,
        ).start()


def _find_contact(key, wa_user_id):
    """Contacto por su BSUID primero y por teléfono después (get_or_create).

    Meta omite el número de los clientes con nombre de usuario, así que la
    identidad estable es el business_scoped_user_id. `phone` guarda el número
    si llegó y, si no, el propio BSUID: sirve igual como clave y como destino
    (kapso.destination lo manda en "recipient").
    """
    contact = None
    if wa_user_id:
        contact = WhatsAppContact.objects.filter(wa_user_id=wa_user_id).first()
    if contact is None:
        contact, _ = WhatsAppContact.objects.get_or_create(
            phone=key, defaults={"wa_user_id": wa_user_id}
        )
    return contact


def _ya_tratado(wamid):
    """True si ese wamid ya quedó registrado en la conversación.

    Atajo barato para descartar los acuses repetidos antes de la espera de
    gracia de _handle_outbound. Quien garantiza que no se dupliquen es
    ChatMessage.claim, no esto.
    """
    return bool(wamid) and ChatMessage.objects.filter(wamid=wamid[:128]).exists()


def _close_events(event_ids, status, error=""):
    WebhookEvent.objects.filter(pk__in=event_ids).update(status=status, error=error)


def _turn_loop_safe(phone):
    try:
        _turn_loop(phone)
    except Exception:
        logger.exception("Error en el loop de turnos de %s", phone)
        # Se libera el teléfono (no los mensajes): el siguiente que llegue
        # arranca un loop nuevo y arrastra lo que quedó pendiente
        with _pending_guard:
            _active.discard(phone)
    finally:
        close_old_connections()


def _turn_loop(phone):
    """Único loop por contacto: espera, corre el turno, repite hasta vaciar."""
    close_old_connections()
    while True:
        stop_typing = threading.Event()
        _start_typing(phone, stop_typing)
        try:
            batch = _wait_and_drain(phone)
            if batch is None:
                return
            _run_turn(phone, batch)
        finally:
            stop_typing.set()


def _run_turn(phone, batch):
    """Corre un turno del agente con todos los mensajes acumulados."""
    from apps.whatsapp.agente.turno import discard_turn, record_messages, run_turn

    close_old_connections()
    try:
        contact = WhatsAppContact.objects.get(phone=phone)
    except WhatsAppContact.DoesNotExist:
        return
    phone_number_id = batch["phone_number_id"]
    messages = batch["messages"]

    # Un humano pudo intervenir mientras esperábamos: entonces el agente no
    # responde, solo deja lo que dijo el cliente en el hilo
    if contact.human_handoff or (contact.human_until and contact.human_until > timezone.now()):
        try:
            text = _batch_text(messages, phone_number_id, contact)
            with _phone_lock(phone):
                record_messages(contact, [("user", text)])
        except Exception:
            logger.exception("No se pudo guardar el mensaje del cliente %s en pausa", phone)
        _close_events(batch["event_ids"], WebhookEvent.Status.IGNORED, "agente pausado: humano atendiendo")
        return

    with _phone_lock(phone):
        # Los audios/imágenes se resuelven aquí (descarga + OpenAI) para que el
        # 'escribiendo…' ya esté visible mientras tanto
        text = _batch_text(messages, phone_number_id, contact)

    if not text:
        # Todo lo que llegó fue un sticker que no se pudo leer. No se contesta
        # nada: el cliente hizo un gesto, no una pregunta, y responderle sin
        # haberlo visto solo puede salir mal.
        _remember_unseen(contact, phone)
        _mark_silence(contact, messages)
        _close_events(
            batch["event_ids"], WebhookEvent.Status.IGNORED, "sticker que no se pudo leer"
        )
        return

    with _phone_lock(phone):
        # El último mensaje del lote es sobre el que se reacciona: es el que el
        # cliente tiene delante cuando llega la respuesta
        turn = run_turn(
            contact,
            text,
            phone_number_id=phone_number_id,
            message_id=(messages[-1].get("message_id") or "") if messages else "",
            # Saber que le mandaron un sticker le cambia las ganas de
            # responder con otro
            customer_sticker=any(
                (m.get("media") or {}).get("kind") == "sticker" for m in messages
            ),
        )

        # ¿Escribió mientras el agente pensaba? Entonces esta respuesta ya nació
        # incompleta: se descarta y el lote vuelve a la cola para rehacerse
        # entero. Un turno que ya creó o cambió un pedido NO se puede descartar.
        if _has_pending(phone) and not turn.mutated and batch.get("aborts", 0) < MAX_ABORTS:
            discard_turn(
                contact,
                turn.message_ids,
                previous=turn.previous,
                after=turn.after,
                corte=turn.corte,
                rol=turn.rol,
                area=turn.area,
                hilo=turn.hilo,
            )
            _requeue(phone, batch)
            return

    # Un turno que solo mandó una foto o unos botones no lleva texto detrás: el
    # mensaje ya está en el chat y añadir uno vacío sería un segundo mensaje
    _deliver(contact, phone_number_id, turn)
    if not turn.replies and turn.sticker is None:
        _mark_silence(contact, messages)
    _close_events(batch["event_ids"], WebhookEvent.Status.PROCESSED)


def _mark_silence(contact, messages):
    """Deja constancia de que el agente decidió no contestar este lote.

    Callarse ante un "ok" o un "gracias" es una respuesta, pero no deja nada
    en el chat: para el vigía el último mensaje seguiría siendo del cliente y
    a los pocos minutos correría otro turno con un aviso de "sigue esperando",
    que empuja al modelo a escribir justo lo que había decidido no escribir.
    Se marca como ya rescatado para que el vigía lo respete.

    Se marca el mismo mensaje que el vigía mira, el último guardado de ese
    contacto, y no el último del lote: dos webhooks pueden guardarse en un
    orden y encolarse en otro. Si ese último no es de este lote, es de uno que
    todavía está en la cola, y ese turno decidirá por su cuenta.
    """
    wamids = {m["message_id"][:128] for m in messages if m.get("message_id")}
    logger.info("El agente no contestó nada a %s", contact.phone)
    ultimo = (
        ChatMessage.objects.filter(phone=contact.phone[:30])
        .order_by("-created_at")
        .first()
    )
    if ultimo is not None and ultimo.wamid in wamids:
        contact.rescued_wamid = ultimo.wamid
        contact.save(update_fields=["rescued_wamid", "updated_at"])


def _deliver(contact, phone_number_id, turn):
    """Manda lo que el turno tenga que decir, en el orden de una persona.

    Primero el texto (uno o dos mensajes, ver turno._split_messages) y de
    último el sticker, que es el remate y no el saludo: el modelo elige el
    sticker mientras llama a las tools, o sea ANTES de escribir, así que
    mandarlo en ese momento lo ponía siempre delante del mensaje.
    """
    for index, chunk in enumerate(turn.replies):
        if index:
            time.sleep(MESSAGE_GAP_SECONDS)
        kapso.send_text(phone_number_id, contact.phone, chunk)
    if turn.sticker is not None:
        if turn.replies:
            time.sleep(MESSAGE_GAP_SECONDS)
        stickers.deliver(contact, turn.sticker, phone_number_id)


def _process_event_safe(event_id):
    close_old_connections()
    try:
        event = WebhookEvent.objects.get(pk=event_id)
    except WebhookEvent.DoesNotExist:
        return
    try:
        _process_event(event)
    except Exception:
        logger.exception("Error procesando webhook %s", event_id)
        event.status = WebhookEvent.Status.FAILED
        import traceback

        event.error = traceback.format_exc()[-2000:]
        event.save(update_fields=["status", "error"])
    finally:
        close_old_connections()


def _handle_outbound(event, outbounds):
    """Detecta intervención humana en los eventos whatsapp.message.sent.

    Un saliente cuyo wamid no registró el backend (SentMessage) lo envió un
    humano del equipo (inbox de Kapso o app de WhatsApp Business): se pausa
    el agente para ese contacto (ventana deslizante) y el mensaje queda
    guardado en el hilo como respuesta del asistente.
    """
    human, unmatched = [], []
    ahora = timezone.now()
    for msg in outbounds:
        if msg["origin"] == "history_sync":
            continue
        if msg["sent_at"] and ahora - msg["sent_at"] > OUTBOUND_FRESH_WINDOW:
            # No es alguien escribiendo: es un mensaje viejo que cambió de
            # estado (lo leyeron en la app). Pausar por esto deja al cliente
            # sin agente media hora por haber abierto su chat.
            continue
        if msg["wamid"] and SentMessage.objects.filter(wamid=msg["wamid"]).exists():
            continue
        if _ya_tratado(msg["wamid"]):
            # Ya lo tratamos: esto es un acuse (enviado/entregado/leído) del
            # MISMO mensaje. WhatsApp manda varios por mensaje —a un chat del
            # 15/09 le llegaron 38 del mismo wamid— y cada uno renovaba la
            # pausa y metía otra copia del texto en el hilo del modelo. Es un
            # atajo, no la garantía: el acuse que llega mientras el primero
            # se procesa ve la tabla vacía y sigue (ver ChatMessage.claim).
            continue
        if msg["origin"] == "business_app":
            human.append(msg)  # la app del celular siempre es un humano
        else:
            unmatched.append(msg)

    # El webhook puede llegar antes de que _record_sent guarde el wamid de un
    # envío del propio sistema: gracia corta y segunda verificación
    if unmatched:
        time.sleep(3)
        close_old_connections()
        for msg in unmatched:
            if msg["wamid"] and SentMessage.objects.filter(wamid=msg["wamid"]).exists():
                continue
            human.append(msg)

    if not human:
        event.status = WebhookEvent.Status.IGNORED
        event.error = "salientes del propio sistema o cambios de estado"
        event.save(update_fields=["status", "error"])
        return

    from apps.whatsapp.agente.turno import record_messages

    pause = timedelta(minutes=settings.WHATSAPP_HUMAN_PAUSE_MINUTES)
    groups = {}
    for msg in human:
        key = msg["phone"] or msg["wa_user_id"]
        if key:
            groups.setdefault(key, []).append(msg)

    algo_nuevo = False
    for key, messages in groups.items():
        contact = _find_contact(key, messages[0]["wa_user_id"])
        phone = contact.phone
        event.contact_phone = phone
        # El cliente también puede citar lo que dijo el humano del equipo, y
        # guardarlo es además lo que distingue el mensaje de su propio acuse:
        # el que no logra crear la fila es una copia y no cuenta como turno
        nuevos = [
            msg
            for msg in messages
            if ChatMessage.claim(
                msg["wamid"],
                phone,
                ChatMessage.Direction.OUTBOUND,
                msg["text"],
                author=ChatMessage.Author.HUMAN,
            )[1]
        ]
        if not nuevos:
            continue
        algo_nuevo = True
        contact.human_until = timezone.now() + pause
        contact.save(update_fields=["human_until", "updated_at"])
        try:
            with _phone_lock(contact.phone):
                record_messages(
                    contact, [("team", m["text"]) for m in nuevos]
                )
        except Exception:
            logger.exception("No se pudo guardar el mensaje humano en el hilo de %s", phone)

    if not algo_nuevo:
        event.status = WebhookEvent.Status.IGNORED
        event.error = "acuses de mensajes que ya habíamos tratado"
        event.save(update_fields=["status", "error", "contact_phone"])
        return

    # Los wamids de lo que enviamos solo sirven para reconocer nuestros propios
    # salientes, que llegan en segundos. La conversación (ChatMessage) NO se
    # borra: es el único registro de los pedidos que el equipo cierra a mano.
    stale = timezone.now() - timedelta(days=7)
    SentMessage.objects.filter(created_at__lt=stale).delete()
    # Un archivo que el dueño mandó y nunca llegó a guardar como sticker: pesa
    # megas y ya no significa nada, porque la conversación donde iba a nombrarlo
    # terminó hace rato
    StickerDraft.objects.filter(created_at__lt=timezone.now() - DRAFT_TTL).delete()

    event.status = WebhookEvent.Status.PROCESSED
    event.error = ""
    event.save(update_fields=["status", "error", "contact_phone"])


def _process_event(event):
    allowed = settings.KAPSO_PHONE_NUMBER_IDS

    # Lo que Meta rechazó después de aceptarlo Kapso: se anota y, si iba para
    # el dueño, se reintenta por la otra vía. El evento sigue su camino normal.
    failures = [
        f for f in rechazos.extract_failures(_iter_entries(event.payload))
        if not allowed or not f["phone_number_id"] or f["phone_number_id"] in allowed
    ]
    if failures:
        rechazos.handle_failures(failures)

    outbounds = extract_outbound_messages(event.payload)
    if allowed:
        outbounds = [
            m for m in outbounds if not m["phone_number_id"] or m["phone_number_id"] in allowed
        ]
    if outbounds:
        _handle_outbound(event, outbounds)
        return

    inbounds = extract_inbound_messages(event.payload)

    if allowed:
        known = [m for m in inbounds if not m["phone_number_id"] or m["phone_number_id"] in allowed]
        if inbounds and not known:
            event.status = WebhookEvent.Status.IGNORED
            event.error = f"phone_number_id desconocido: {inbounds[0]['phone_number_id']}"
            event.save(update_fields=["status", "error"])
            return
        inbounds = known

    if not inbounds:
        event.status = WebhookEvent.Status.IGNORED
        event.save(update_fields=["status"])
        return

    # Agrupa el lote por contacto conservando el orden: los mensajes seguidos
    # de una misma persona (buffering de Kapso) van en UN solo turno del agente
    groups = {}
    for msg in inbounds:
        key = msg["phone"] or msg["wa_user_id"]
        groups.setdefault(key, []).append(msg)

    for key, messages in groups.items():
        first = messages[0]
        phone_number_id = next((m["phone_number_id"] for m in messages if m["phone_number_id"]), "")

        contact = _find_contact(key, first["wa_user_id"])
        updates = ["last_message_at", "updated_at"]
        contact.last_message_at = timezone.now()
        if first["wa_user_id"] and contact.wa_user_id != first["wa_user_id"]:
            contact.wa_user_id = first["wa_user_id"]
            updates.append("wa_user_id")
        if first["username"] and contact.username != first["username"]:
            contact.username = first["username"][:64]
            updates.append("username")
        if first["contact_name"] and contact.profile_name != first["contact_name"]:
            contact.profile_name = first["contact_name"][:200]
            updates.append("profile_name")
        if phone_number_id and contact.last_phone_number_id != phone_number_id:
            contact.last_phone_number_id = phone_number_id
            updates.append("last_phone_number_id")
        location = next(
            (m["location"] for m in reversed(messages) if m.get("location")), None
        )
        if location:
            contact.last_location_lat = Decimal(str(round(location["lat"], 7)))
            contact.last_location_lng = Decimal(str(round(location["lng"], 7)))
            contact.last_location_at = timezone.now()
            contact.last_location_label = location.get("label") or ""
            updates += [
                "last_location_lat",
                "last_location_lng",
                "last_location_at",
                "last_location_label",
            ]
        contact.save(update_fields=updates)
        if location:
            # El pedido pudo tomarse sin ella (ver missing.py): si llega ahora,
            # entra sola al pedido en vez de esperar a que alguien la copie.
            try:
                missing.attach_location(
                    contact, contact.last_location_lat, contact.last_location_lng
                )
            except Exception:
                logger.exception("No se pudo aplicar la ubicación a los pedidos abiertos")

        event.contact_phone = contact.phone
        event.phone_number_id = phone_number_id

        if contact.is_blocked or not settings.WHATSAPP_AGENT_ENABLED:
            event.status = WebhookEvent.Status.IGNORED
            event.error = "contacto bloqueado" if contact.is_blocked else "agente desactivado"
            event.save(update_fields=["status", "error", "contact_phone", "phone_number_id"])
            continue

        # Guardarlos sirve para resolver la cita cuando el cliente responde
        # deslizando, y de paso para reconocer el webhook repetido: el mensaje
        # que no logra crear su fila ya lo recibimos antes, y volver a
        # encolarlo sería contestar dos veces lo mismo
        messages = [
            msg
            for msg in messages
            if ChatMessage.claim(
                msg["message_id"],
                contact.phone,
                ChatMessage.Direction.INBOUND,
                msg["text"],
                author=ChatMessage.Author.CUSTOMER,
            )[1]
        ]
        if not messages:
            event.status = WebhookEvent.Status.IGNORED
            event.error = "mensajes que ya habíamos recibido"
            event.save(
                update_fields=["status", "error", "contact_phone", "phone_number_id"]
            )
            continue

        paused_by_human = contact.human_until and contact.human_until > timezone.now()
        if contact.human_handoff or paused_by_human:
            # Un humano está atendiendo: no se responde, pero lo que dice el
            # cliente queda en el hilo para que el agente retome con contexto
            from apps.whatsapp.agente.turno import record_messages

            try:
                text = _batch_text(messages, phone_number_id)
                with _phone_lock(contact.phone):
                    record_messages(contact, [("user", text)])
            except Exception:
                logger.exception("No se pudo guardar el mensaje del cliente %s en pausa", contact.phone)
            event.status = WebhookEvent.Status.IGNORED
            event.error = "agente pausado: humano atendiendo"
            event.save(update_fields=["status", "error", "contact_phone", "phone_number_id"])
            continue

        # No se responde aquí: los mensajes van a la cola del contacto y su
        # loop decide cuándo llamar al agente (una respuesta por ráfaga)
        _enqueue_turn(contact, messages, phone_number_id, event.pk)
        event.status = WebhookEvent.Status.PENDING
        event.error = "en cola: esperando a que el cliente termine de escribir"
        event.save(update_fields=["status", "error", "contact_phone", "phone_number_id"])
