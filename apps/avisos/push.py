"""Envío de avisos Web Push a los celulares del equipo.

El mensaje viaja en el formato declarativo de WebKit (``web_push: 8030``): los
iPhone con iOS 18.4 o posterior lo muestran solos, aunque el service worker
falle. En los demás navegadores lo dibuja ``sw.js``, que lee ese mismo JSON.
"""

import json
import logging
from functools import lru_cache

import requests
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.conf import settings
from django.utils import timezone
from py_vapid import Vapid02, b64urlencode
from pywebpush import WebPushException, webpush

logger = logging.getLogger(__name__)

# Un servicio de push que no contesta no puede dejar colgado el request.
SEND_TIMEOUT = 8

# El navegador ya no existe o quitó el permiso: la suscripción no revive.
GONE = {404, 410}


@lru_cache(maxsize=2)
def _vapid(private_key):
    return Vapid02.from_string(private_key)


def is_configured():
    return bool(settings.VAPID_PRIVATE_KEY)


def public_key():
    """La llave pública que pide el navegador. Sale de la privada, así nunca
    quedan desparejadas en las variables de entorno."""
    raw = _vapid(settings.VAPID_PRIVATE_KEY).public_key.public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint
    )
    key = b64urlencode(raw)
    return key.decode() if isinstance(key, bytes) else key


def send(subscription, *, title, body, path="/", tag="", ttl=120, silent=False):
    """Manda un aviso a un celular. Nunca lanza.

    Devuelve ``(ok, motivo)``. ``ok`` significa que Apple o Google aceptaron el
    aviso, no que el celular ya lo mostró. ``ttl`` son los segundos que lo
    guardan si el celular no tiene conexión. ``silent`` lo muestra sin sonar.
    """
    message = {
        "web_push": 8030,
        "notification": {
            "title": title,
            "body": body,
            "navigate": f"{settings.PUSH_APP_URL.rstrip('/')}{path}",
            "lang": "es-CO",
            "tag": tag,
            "silent": silent,
        },
    }
    try:
        webpush(
            subscription_info={
                "endpoint": subscription.endpoint,
                "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
            },
            data=json.dumps(message),
            vapid_private_key=_vapid(settings.VAPID_PRIVATE_KEY),
            vapid_claims={"sub": settings.VAPID_SUBJECT},
            ttl=ttl,
            headers={"Urgency": "normal" if silent else "high"},
            timeout=SEND_TIMEOUT,
        )
    except WebPushException as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status in GONE:
            subscription.delete()
            return False, "expired"
        logger.warning(
            "Aviso push rechazado (suscripción %s): %s %s",
            subscription.pk, status, exc.response.text[:200] if exc.response is not None else exc,
        )
        return False, "rejected"
    except requests.RequestException as exc:
        # Solo el tipo: el mensaje de requests trae la dirección del celular.
        logger.warning(
            "Aviso push sin respuesta (suscripción %s): %s",
            subscription.pk, type(exc).__name__,
        )
        return False, "unreachable"
    except Exception:
        logger.exception("Aviso push falló (suscripción %s)", subscription.pk)
        return False, "error"

    subscription.last_sent_at = timezone.now()
    subscription.save(update_fields=["last_sent_at"])
    return True, ""
