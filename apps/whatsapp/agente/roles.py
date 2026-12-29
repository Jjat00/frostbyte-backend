"""Quién escribe y qué puede tocar.

Frosty atiende a dos tipos de gente por el mismo número de WhatsApp: los
clientes, que piden, y el equipo, que maneja el negocio (la carta, los
stickers, el tono, los gastos). El rol sale del número que llega firmado en el
webhook y de las listas del panel (`AgentSettings.owner_phones` y
`bookkeeping_phones`), nunca de lo que diga el chat ni de lo que decida el
modelo.

La regla es asimétrica a propósito: alguien del equipo puede ser cliente (el
dueño también pide domicilios), pero un cliente nunca es del equipo. Por eso
pasar del equipo a cliente lo puede pedir el chat (bajar de permisos no abre
nada), y lo contrario solo vale para un número que ya está en las listas.

Tres capas, ninguna depende del modelo:
1. El portero (`rol_del_turno`) decide con qué agente habla cada mensaje.
2. Cada agente arma su propia lista de tools: la del cliente no tiene nada
   del equipo.
3. Cada tool del equipo vuelve a mirar el número antes de actuar (`custodiar`).
   Si mañana un cambio en las capas 1 o 2 le abre a un cliente una tool que
   cambia precios, la tool se niega sola.
"""

import functools
import logging
from datetime import timedelta

from django.utils import timezone

from apps.whatsapp.models import AgentSettings

logger = logging.getLogger(__name__)

CLIENTE = "cliente"
EQUIPO = "equipo"

# Cuánto dura el modo cliente de alguien del equipo desde su último mensaje.
# Pedir un domicilio toma minutos; dos horas sin escribir es que ya terminó, y
# lo siguiente que mande casi seguro es del negocio.
MODO_CLIENTE = timedelta(hours=2)


def es_dueno(contact):
    return AgentSettings.load().is_owner(contact.phone)


def puede_anotar(contact):
    return AgentSettings.load().can_keep_books(contact.phone)


def puede_registrar_sanidad(contact):
    return AgentSettings.load().can_log_sanitary(contact.phone)


def es_del_equipo(contact):
    """True si el número está en alguna de las listas del equipo.

    Un BSUID nunca lo está: las dos listas comparan dígitos (ver
    AgentSettings.is_owner), así que quien oculta su número es cliente.
    """
    config = AgentSettings.load()
    return config.is_owner(contact.phone) or config.can_log_sanitary(contact.phone)


def en_modo_cliente(contact):
    """True si alguien del equipo está pidiendo como cliente ahora mismo."""
    hasta = getattr(contact, "client_mode_until", None)
    return bool(hasta and hasta > timezone.now())


def rol_del_turno(contact):
    """Con qué agente habla este contacto ahora: CLIENTE o EQUIPO.

    Un cliente siempre es CLIENTE, tenga lo que tenga guardado: el modo
    cliente solo cuenta para quien ya es del equipo, y nada de lo que haya en
    el contacto convierte a un cliente en equipo.
    """
    if not es_del_equipo(contact):
        return CLIENTE
    return CLIENTE if en_modo_cliente(contact) else EQUIPO


class RolDecidido(str):
    """Un rol que ya pasó por el portero en este turno.

    El permiso se mira UNA vez por turno y de ahí salen el agente, sus
    tools, su prompt y su hilo. Si cada pieza lo volviera a mirar, quitar un
    número de la lista justo entre dos de ellas dejaría al agente de clientes
    leyendo el hilo del equipo. Lo que sí se mira en cada llamada es la tool
    del equipo (custodiar), que es la que toca algo.
    """


def rol_efectivo(contact, rol=None):
    """El rol con el que de verdad se arma el turno, como RolDecidido.

    Sin `rol`, el del portero. Con uno pedido por quien llama (domicilios
    fuerza CLIENTE), se respeta salvo que sea EQUIPO para un número que no es
    del equipo: eso nunca se concede, venga de donde venga. Un RolDecidido se
    devuelve tal cual: ya se decidió en este turno.
    """
    if isinstance(rol, RolDecidido):
        return rol
    if rol is None:
        return RolDecidido(rol_del_turno(contact))
    if rol == EQUIPO and not es_del_equipo(contact):
        logger.warning("Se pidió el rol del equipo para %s, que no lo es", contact.phone)
        return RolDecidido(CLIENTE)
    return RolDecidido(rol)


def pasar_a_cliente(contact):
    """Deja a alguien del equipo pidiendo como cliente por MODO_CLIENTE.

    Para un cliente no hace nada: ya lo es.
    """
    if not es_del_equipo(contact):
        return
    contact.client_mode_until = timezone.now() + MODO_CLIENTE
    contact.save(update_fields=["client_mode_until", "updated_at"])


def volver_al_equipo(contact):
    """Saca del modo cliente: el siguiente mensaje lo atiende Frosty Equipo."""
    if not contact.client_mode_until:
        return
    contact.client_mode_until = None
    contact.save(update_fields=["client_mode_until", "updated_at"])


NEGADO = (
    "NO: esta acción es solo del equipo de Frostbyte y este chat no lo es. No se "
    "hizo nada. Dile que eso lo maneja el equipo, sin dar más detalles."
)


def custodiar(tools, contact, permiso):
    """Hace que cada tool de `tools` vuelva a comprobar el permiso al llamarla.

    `permiso(contact)` se evalúa en el momento de la llamada, con la
    configuración de ese instante: si quitan un número de la lista del panel a
    mitad de un turno, la tool siguiente ya se niega. Devuelve la misma lista,
    con las tools modificadas en sitio.
    """
    for herramienta in tools:
        original = herramienta.func

        @functools.wraps(original)
        def custodiada(*args, _original=original, _nombre=herramienta.name, **kwargs):
            if not permiso(contact):
                logger.warning(
                    "Tool del equipo %s negada a %s: el número no tiene permiso",
                    _nombre,
                    contact.phone,
                )
                return NEGADO
            return _original(*args, **kwargs)

        herramienta.func = custodiada
    return tools
