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

from .models import AgentSettings

logger = logging.getLogger(__name__)


def es_dueno(contact):
    return AgentSettings.load().is_owner(contact.phone)


def puede_anotar(contact):
    return AgentSettings.load().can_keep_books(contact.phone)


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
