"""Llamados de mesa: a quién se le avisa, cada cuánto y quién lo toma.

Cuando un cliente toca "Pedir atención" el aviso les suena a todos los que
están en turno. Se repite cada ``REPEAT_EVERY`` hasta que alguien toca "Voy" o
se cumplen ``MAX_ROUNDS``. Al tomarlo, a los demás se les cambia el aviso en
silencio por "Ya va Laura".

Cada ronda se reclama con un update condicionado: aunque la vean a la vez el
request y el hilo que repite (o dos procesos), solo uno la manda.
"""

import logging
import threading
import time
from datetime import timedelta

from django.db import close_old_connections
from django.db.models import F
from django.utils import timezone

from . import push
from .models import PushSubscription, Shift, TableCall

logger = logging.getLogger(__name__)

REPEAT_EVERY = timedelta(seconds=90)
MAX_ROUNDS = 4
CHECK_SECONDS = 10


def background(fn, *args):
    """Corre ``fn`` en un hilo: el cliente no espera a que respondan Apple y Google."""

    def run():
        try:
            fn(*args)
        except Exception:
            logger.exception("Falló un aviso de mesa")
        finally:
            close_old_connections()

    threading.Thread(target=run, name="avisos-mesa", daemon=True).start()


def subscriptions_on_duty():
    return PushSubscription.objects.filter(user__in=Shift.active().values("user"))


def is_available(user=None):
    """Si tiene sentido ofrecer el botón: que esté activado y a alguien le suene.

    Con el interruptor apagado solo lo ve el equipo con sesión, para practicar
    antes de abrirlo a los clientes.
    """
    from apps.orders.models import StoreSettings

    store = StoreSettings.load()
    return (
        push.is_configured()
        and store.is_open
        and (store.table_calls_enabled or getattr(user, "is_staff_member", False))
        and subscriptions_on_duty().exists()
    )


def display_name(user):
    """Nombre para mostrar al cliente y al equipo. Nunca el usuario de ingreso."""
    return (user.first_name.strip() if user else "") or "Alguien del equipo"


def _send_all(subscriptions, message, only_if_waiting=None):
    # Un hilo por celular: uno que no responde no retrasa a los demás.
    for subscription in subscriptions:
        background(_send_one, subscription, message, only_if_waiting)


def _send_one(subscription, message, only_if_waiting=None):
    # Alguien pudo tomarlo mientras se preparaba la ronda: sonar después de
    # "Ya va Laura" mandaría a otra persona a la misma mesa.
    if only_if_waiting and not TableCall.waiting().filter(pk=only_if_waiting).exists():
        return
    push.send(subscription, **message)


def notify_round(call_id):
    """Manda la ronda que toca, si nadie la ha mandado ni ha tomado el llamado."""
    now = timezone.now()
    claimed = (
        TableCall.waiting()
        .filter(pk=call_id, next_notify_at__lte=now, rounds__lt=MAX_ROUNDS)
        .update(rounds=F("rounds") + 1, next_notify_at=now + REPEAT_EVERY)
    )
    if not claimed:
        return False
    call = TableCall.objects.select_related("table").get(pk=call_id)
    minutes = int((now - call.created_at).total_seconds() // 60)
    waited = "1 minuto" if minutes <= 1 else f"{minutes} minutos"
    _send_all(
        subscriptions_on_duty(),
        {
            "title": f"{call.table.table_name}, piso {call.table.floor}",
            "body": "Pide atención. Toca para decir «Voy»."
            if call.rounds == 1
            else f"Sigue esperando hace {waited}. Toca para decir «Voy».",
            "path": "/avisos",
            "tag": call.tag,
            "ttl": int(REPEAT_EVERY.total_seconds()),
        },
        only_if_waiting=call.pk,
    )
    return True


def take(call, user):
    """``user`` va a la mesa. False si otra persona se adelantó o ya se cerró."""
    now = timezone.now()
    won = (
        TableCall.waiting()
        .filter(pk=call.pk)
        .update(taken_by=user, taken_at=now, closed_at=now, next_notify_at=None)
    )
    call.refresh_from_db()
    if won:
        _replace(call, f"Ya va {display_name(user)}.", exclude=user)
    return bool(won)


def cancel(call):
    """El cliente ya no necesita a nadie."""
    if TableCall.waiting().filter(pk=call.pk).update(
        closed_at=timezone.now(), next_notify_at=None
    ):
        _replace(call, "Ya no necesita atención.")
    call.refresh_from_db()


def _replace(call, body, exclude=None):
    subscriptions = subscriptions_on_duty()
    if exclude is not None:
        subscriptions = subscriptions.exclude(user=exclude)
    _send_all(
        subscriptions,
        {
            "title": f"{call.table.table_name}, piso {call.table.floor}",
            "body": body,
            "path": "/avisos",
            "tag": call.tag,
            "silent": True,
        },
    )


def end_of_day():
    """Al cerrar el local terminan los turnos y los llamados pendientes."""
    now = timezone.now()
    Shift.objects.filter(ended_at__isnull=True).update(ended_at=now)
    TableCall.objects.filter(closed_at__isnull=True).update(closed_at=now, next_notify_at=None)


def sweep():
    """Una pasada: vence los viejos y repite los que nadie ha tomado."""
    TableCall.close_expired()
    due = TableCall.waiting().filter(next_notify_at__lte=timezone.now(), rounds__lt=MAX_ROUNDS)
    for call_id in list(due.values_list("pk", flat=True)):
        notify_round(call_id)


def _loop():
    while True:
        time.sleep(CHECK_SECONDS)
        try:
            close_old_connections()
            sweep()
        except Exception:
            logger.exception("Falló la repetición de los llamados de mesa")
        finally:
            close_old_connections()


def start():
    """Arranca la repetición. Solo la llama el servidor (config/asgi.py)."""
    if not push.is_configured():
        return None
    thread = threading.Thread(target=_loop, name="avisos-repetir", daemon=True)
    thread.start()
    return thread
