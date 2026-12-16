"""Recordatorios de Sanidad por WhatsApp a quien trabaja en la barra.

Dos momentos, los dos atados a la apertura y el cierre que se marcan en el
panel (StoreStatusEvent), porque el horario del local cambia de un día a otro:

- **Al abrir**: una hora después de abrir, si todavía falta la temperatura de
  apertura de algún equipo. Lo manda el vigía de WhatsApp, que revisa cada
  minuto (whatsapp.watchdog._una_vuelta).
- **Al cerrar**: en el momento de cerrar desde el panel, si falta la
  temperatura de cierre o alguna limpieza diaria de la jornada. Quien cierra
  todavía está en el local para anotarlo.

Va a los números de Sanidad de la configuración de Frosty (sanitary_phones).
Quien no le ha escrito a Frosty en las últimas 24 h solo recibe una plantilla
aprobada por Meta (WHATSAPP_SANIDAD_TEMPLATE, un parámetro con la lista); si
la plantilla falla, se intenta como texto libre, que llega si la ventana
está abierta.

AvisoSanidad guarda lo enviado (uno por jornada y tipo): ni un reinicio ni un
segundo cierre en la misma noche lo repiten. Apagado por defecto
(SANIDAD_RECORDATORIOS_ENABLED): en local el .env tiene las credenciales de
Kapso y cada prueba le escribiría a la barra. Además se puede apagar desde
la configuración de Frosty (sanitary_reminders).
"""

import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, close_old_connections
from django.utils import timezone

from . import resumen as calculos
from .models import AvisoSanidad, Frecuencia, TareaLimpieza, inicio_jornada, jornada_de

logger = logging.getLogger(__name__)

ESPERA_TRAS_ABRIR = timedelta(hours=1)
# Pasado esto desde la apertura, ya no se manda el de apertura: llegaría tarde.
LIMITE_TRAS_ABRIR = timedelta(hours=4)

# Texto de la plantilla tal como se registra en Meta (categoría Utilidad).
# El respaldo en texto libre usa el mismo. Si se cambia aquí, hay que
# cambiar la plantilla en Kapso.
TEMPLATE_TEXT = (
    "🧊 Recordatorio de Sanidad\n"
    "Falta anotar: {{1}}\n"
    "Respóndeme aquí con la temperatura o lo que limpiaste, o márcalo en el panel."
)


def _activos():
    from apps.whatsapp.models import AgentSettings

    if not settings.SANIDAD_RECORDATORIOS_ENABLED:
        return None
    config = AgentSettings.load()
    if not config.sanitary_reminders:
        return None
    return config


def faltantes(tipo, ahora=None):
    """Lo que falta de la jornada, en una línea. Vacío si no falta nada."""
    ahora = ahora or timezone.now()
    partes = []
    momento = AvisoSanidad.Tipo.APERTURA if tipo == AvisoSanidad.Tipo.APERTURA else AvisoSanidad.Tipo.CIERRE
    equipos = [t["equipo"] for t in calculos.temperaturas_de_hoy(ahora) if not t[momento]]
    if equipos:
        cuando = "al abrir" if tipo == AvisoSanidad.Tipo.APERTURA else "al cerrar"
        partes.append(f"temperatura {cuando} de {', '.join(equipos)}")
    if tipo == AvisoSanidad.Tipo.CIERRE:
        ids_diarias = set(
            TareaLimpieza.objects.filter(frecuencia=Frecuencia.DIARIA).values_list("id", flat=True)
        )
        diarias = [t for t in calculos.limpieza_pendiente(ahora) if t["id"] in ids_diarias]
        if diarias:
            partes.append("limpieza de " + ", ".join(t["nombre"].lower() for t in diarias))
    return "; ".join(partes)


def _enviar(config, texto):
    from apps.whatsapp import kapso

    numeros = sorted(config.sanitary_numbers())
    ids = settings.KAPSO_PHONE_NUMBER_IDS
    if not numeros or not ids:
        return False
    algun_ok = False
    for numero in numeros:
        ok = kapso.send_template(
            ids[0], numero, settings.WHATSAPP_SANIDAD_TEMPLATE,
            settings.WHATSAPP_REPORT_TEMPLATE_LANGUAGE, [texto],
        )
        if not ok:
            logger.warning("Plantilla de Sanidad falló; se intenta como texto libre")
            ok = kapso.send_text(ids[0], numero, TEMPLATE_TEXT.replace("{{1}}", texto))
        algun_ok = algun_ok or bool(ok)
    return algun_ok


def _avisar(config, tipo, ahora):
    """Manda el recordatorio si falta algo y no se ha mandado en la jornada."""
    texto = faltantes(tipo, ahora)
    if not texto or not config.sanitary_numbers():
        return False
    jornada = jornada_de(ahora)
    if AvisoSanidad.objects.filter(jornada=jornada, tipo=tipo).exists():
        return False
    try:
        # La fila va antes del envío: si dos procesos llegan a la vez, uno solo manda
        AvisoSanidad.objects.create(jornada=jornada, tipo=tipo, texto=texto)
    except IntegrityError:
        return False
    return _enviar(config, texto)


def barrer(ahora=None):
    """El de apertura: una hora después de abrir, si falta alguna temperatura."""
    from apps.orders.models import StoreStatusEvent

    config = _activos()
    if config is None:
        return
    ahora = ahora or timezone.now()
    jornada = jornada_de(ahora)
    ultimo = StoreStatusEvent.objects.filter(created_at__lte=ahora).order_by("-created_at").first()
    if ultimo is None or not ultimo.is_open:
        return
    apertura = (
        StoreStatusEvent.objects.filter(is_open=True, created_at__gte=inicio_jornada(jornada))
        .order_by("created_at")
        .first()
    )
    if apertura is None:
        return
    if apertura.created_at + ESPERA_TRAS_ABRIR <= ahora < apertura.created_at + LIMITE_TRAS_ABRIR:
        _avisar(config, AvisoSanidad.Tipo.APERTURA, ahora)


def al_cerrar(evento):
    """El de cierre, al cerrar desde el panel. Corre en un hilo: no frena el panel."""
    if evento.is_open or _activos() is None:
        return

    def _send():
        try:
            config = _activos()
            if config is not None:
                _avisar(config, AvisoSanidad.Tipo.CIERRE, evento.created_at)
        except Exception:
            logger.exception("No se pudo enviar el recordatorio de Sanidad al cerrar")
        finally:
            close_old_connections()

    threading.Thread(target=_send, name="sanidad-cierre", daemon=True).start()
