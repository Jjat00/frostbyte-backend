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

AvisoSanidad reserva el envío (uno por jornada y tipo) y guarda a quién le
llegó: ni un reinicio ni un segundo cierre en la misma noche lo repiten, y si
Kapso falla se reintenta (hasta 3 veces, cada 10 minutos) solo a quien faltó. Apagado por defecto
(SANIDAD_RECORDATORIOS_ENABLED): en local el .env tiene las credenciales de
Kapso y cada prueba le escribiría a la barra. Además se puede apagar desde
la configuración de Frosty (sanitary_reminders).
"""

import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, close_old_connections, transaction
from django.utils import timezone

from . import resumen as calculos
from .models import AvisoSanidad, Frecuencia, TareaLimpieza, jornada_de

logger = logging.getLogger(__name__)

ESPERA_TRAS_ABRIR = timedelta(hours=1)
# Pasado esto desde la apertura, ya no se manda el de apertura: llegaría tarde.
LIMITE_TRAS_ABRIR = timedelta(hours=4)
# Un envío que falló se reintenta cada tanto, pocas veces, y el de cierre solo
# durante la hora siguiente (después ya se fueron).
ESPERA_REINTENTO = timedelta(minutes=10)
MAX_INTENTOS = 3
VENTANA_CIERRE = timedelta(hours=1)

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


def _enviar(config, aviso):
    """Manda el aviso a quien todavía no lo recibió. Deja el estado al día.

    Cada número que confirma se guarda antes de pasar al siguiente: si el
    proceso muere a medias, el reintento no le vuelve a escribir.
    """
    from apps.whatsapp.canal import kapso

    ids = settings.KAPSO_PHONE_NUMBER_IDS
    entregados = {n for n in aviso.entregados.split(",") if n}
    for numero in [n for n in sorted(config.sanitary_numbers()) if n not in entregados] if ids else []:
        ok = kapso.send_template(
            ids[0], numero, settings.WHATSAPP_SANIDAD_TEMPLATE,
            settings.WHATSAPP_REPORT_TEMPLATE_LANGUAGE, [aviso.texto],
        )
        if not ok:
            logger.warning("Plantilla de Sanidad falló; se intenta como texto libre")
            ok = kapso.send_text(ids[0], numero, TEMPLATE_TEXT.replace("{{1}}", aviso.texto))
        if ok:
            entregados.add(numero)
            aviso.entregados = ",".join(sorted(entregados))
            aviso.save(update_fields=["entregados"])
    completo = bool(ids) and all(n in entregados for n in config.sanitary_numbers())
    aviso.estado = AvisoSanidad.Estado.ENVIADO if completo else AvisoSanidad.Estado.FALLIDO
    aviso.save(update_fields=["estado"])
    return completo


def _reservar(jornada, tipo, ahora, momento):
    """La fila del envío, si este proceso es el que debe mandarlo; si no, None.

    Nueva: se crea (única). Fallida, o "enviando" hace rato (el proceso que la
    tomó murió): se toma de nuevo con un update condicionado, que solo gana un
    proceso. Enviada, innecesaria o con todos los intentos gastados: no.
    """
    try:
        with transaction.atomic():
            return AvisoSanidad.objects.create(
                jornada=jornada, tipo=tipo, momento=momento, intentos=1, intentado_en=ahora
            )
    except IntegrityError:
        pass
    aviso = AvisoSanidad.objects.filter(jornada=jornada, tipo=tipo).first()
    if aviso is not None and aviso.estado == AvisoSanidad.Estado.INNECESARIO:
        # No se mandó nada porque no faltaba nada. Un disparo nuevo (otro
        # cierre, una reapertura) vuelve a mirar: puede que ahora sí falte.
        if momento is None or aviso.momento is None or momento <= aviso.momento:
            return None
        tomada = AvisoSanidad.objects.filter(
            pk=aviso.pk, estado=AvisoSanidad.Estado.INNECESARIO, momento=aviso.momento
        ).update(estado=AvisoSanidad.Estado.ENVIANDO, momento=momento, intentos=1, intentado_en=ahora)
        if not tomada:
            return None
        aviso.refresh_from_db()
        return aviso
    if aviso is None or aviso.estado not in (AvisoSanidad.Estado.FALLIDO, AvisoSanidad.Estado.ENVIANDO):
        return None
    if aviso.intentos >= MAX_INTENTOS or ahora - aviso.intentado_en < ESPERA_REINTENTO:
        return None
    tomada = AvisoSanidad.objects.filter(
        pk=aviso.pk, estado=aviso.estado, intentos=aviso.intentos
    ).update(estado=AvisoSanidad.Estado.ENVIANDO, intentos=aviso.intentos + 1, intentado_en=ahora)
    if not tomada:
        return None
    aviso.refresh_from_db()
    return aviso


def _corte(jornada, ahora):
    """Hasta cuándo mirar lo anotado de esa jornada: ahora, sin pasarse de ella."""
    from .models import inicio_jornada

    fin = inicio_jornada(jornada + timedelta(days=1)) - timedelta(microseconds=1)
    return min(ahora, fin)


def _avisar(config, tipo, jornada, momento, ahora):
    """Manda el recordatorio si falta algo y no ha llegado en la jornada.

    Lo que falta se mira justo antes de cada intento (hasta ahora, dentro de
    la jornada): si mientras tanto lo anotaron, el aviso ya no sale.
    """
    if not config.sanitary_numbers():
        return False
    aviso = _reservar(jornada, tipo, ahora, momento)
    if aviso is None:
        return False
    texto = faltantes(tipo, _corte(jornada, ahora))
    if not texto:
        aviso.estado = AvisoSanidad.Estado.INNECESARIO
        aviso.save(update_fields=["estado"])
        return False
    aviso.texto = texto
    aviso.save(update_fields=["texto"])
    return _enviar(config, aviso)


def _apertura_vigente(ahora):
    """La apertura del estado abierto actual, o None si el local está cerrado."""
    from apps.orders.models import StoreStatusEvent

    ultimo = StoreStatusEvent.objects.filter(created_at__lte=ahora).order_by("-created_at").first()
    if ultimo is None or not ultimo.is_open:
        return None
    # Varios "abrir" seguidos sin cerrar: cuenta el primero de esa racha
    cierre_previo = (
        StoreStatusEvent.objects.filter(is_open=False, created_at__lt=ultimo.created_at)
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    racha = StoreStatusEvent.objects.filter(is_open=True, created_at__lte=ahora)
    if cierre_previo is not None:
        racha = racha.filter(created_at__gt=cierre_previo)
    return racha.order_by("created_at").first()


def barrer(ahora=None):
    """Cada minuto, desde el vigía.

    - Apertura: una hora después de la apertura vigente (la de ahora, no la
      primera del día si se cerró y se volvió a abrir), si falta alguna
      temperatura de apertura y no se ha enviado en la jornada.
    - Reintento del de cierre que falló, durante la hora siguiente al cierre.
    """
    config = _activos()
    if config is None:
        return
    ahora = ahora or timezone.now()
    apertura = _apertura_vigente(ahora)
    if apertura is not None and apertura.created_at + ESPERA_TRAS_ABRIR <= ahora < apertura.created_at + LIMITE_TRAS_ABRIR:
        _avisar(config, AvisoSanidad.Tipo.APERTURA, jornada_de(ahora), apertura.created_at, ahora)

    pendiente = (
        AvisoSanidad.objects.filter(
            tipo=AvisoSanidad.Tipo.CIERRE,
            estado__in=[AvisoSanidad.Estado.FALLIDO, AvisoSanidad.Estado.ENVIANDO],
            momento__gte=ahora - VENTANA_CIERRE,
        )
        .order_by("-momento")
        .first()
    )
    if pendiente is not None:
        _avisar(config, AvisoSanidad.Tipo.CIERRE, pendiente.jornada, pendiente.momento, ahora)


def al_cerrar(evento):
    """El de cierre, al cerrar desde el panel. Corre en un hilo: no frena el panel."""
    if evento.is_open or _activos() is None:
        return

    def _send():
        try:
            config = _activos()
            if config is not None:
                _avisar(
                    config, AvisoSanidad.Tipo.CIERRE, jornada_de(evento.created_at),
                    evento.created_at, max(evento.created_at, timezone.now()),
                )
        except Exception:
            logger.exception("No se pudo enviar el recordatorio de Sanidad al cerrar")
        finally:
            close_old_connections()

    threading.Thread(target=_send, name="sanidad-cierre", daemon=True).start()
