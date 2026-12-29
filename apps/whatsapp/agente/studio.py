"""El grafo completo de Frosty para `langgraph dev`: verlo y probarlo.

    portero -> clientes | equipo (memoria -> recepcion -> áreas)

Es para desarrollo. En producción el paso entre clientes y equipo lo hace
turno.run_turn, porque cada uno guarda su propio hilo; aquí van en un solo
dibujo. Los dos agentes son los mismos de producción (turno.construir_agente),
con sus prompts y sus tools de verdad.

Las tools escriben en la base que diga DATABASE_URL, así que solo arranca
contra una base local. No le escribe a nadie: aquí se quitan las claves de
Kapso y de las notificaciones, que son por donde saldrían también los avisos
que dispara un cambio (cerrar el local, pedir una persona).

Cómo usarlo: ver "Ver el grafo en LangGraph Studio" en docs/whatsapp-agent.md.
"""

import os

# Los nodos usan el ORM y Studio llama a la fábrica desde un hilo asíncrono
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
os.environ["DISABLE_WHATSAPP_WATCHDOG"] = "1"

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402

from apps.whatsapp.agente import roles, turno  # noqa: E402
from apps.whatsapp.agente.clientes.tools import TurnContext, normalize_phone  # noqa: E402
from apps.whatsapp.agente.equipo.grafo import EstadoEquipo  # noqa: E402
from apps.whatsapp.models import AgentSettings, WhatsAppContact  # noqa: E402

settings.KAPSO_API_KEY = ""
settings.VAPID_PRIVATE_KEY = ""

LOCALES = {"localhost", "127.0.0.1", "::1", "db", ""}


def _exigir_base_local():
    host = settings.DATABASES["default"].get("HOST") or ""
    if host not in LOCALES:
        raise RuntimeError(
            f"Studio solo corre contra una base local y DATABASE_URL apunta a {host}: "
            "lo que pruebes ahí cambiaría datos reales."
        )


def _quien_escribe():
    """El contacto con el que se prueba: FROSTY_STUDIO_CELULAR o el dueño."""
    config = AgentSettings.load()
    celular = os.environ.get("FROSTY_STUDIO_CELULAR") or config.owner_phones.split(",")[0].strip()
    if not celular:
        raise RuntimeError(
            "Pon FROSTY_STUDIO_CELULAR con el número de quien escribe, o un dueño en la "
            "configuración del agente de esta base."
        )
    contacto, _ = WhatsAppContact.objects.get_or_create(phone=normalize_phone(celular))
    return contacto


def construir_completo(contact, turn):
    """portero, los dos agentes y el paso de uno al otro."""

    def portero(state):
        contact.refresh_from_db(fields=["client_mode_until"])
        return {}

    def quien_atiende(state):
        return roles.rol_del_turno(contact)

    def si_cambio_a(otro):
        # Una sola vez por mensaje, como en run_turn
        def decidir(state):
            if turn.nuevo_rol != otro:
                return END
            turn.nuevo_rol, turn.puede_cambiar_de_rol = None, False
            return otro

        return decidir

    grafo = StateGraph(EstadoEquipo)
    grafo.add_node("portero", portero)
    grafo.add_node(roles.CLIENTE, turno.construir_agente(contact, turn, roles.CLIENTE))
    grafo.add_edge(START, "portero")
    destinos = [roles.CLIENTE]
    if roles.es_del_equipo(contact):
        grafo.add_node(roles.EQUIPO, turno.construir_agente(contact, turn, roles.EQUIPO))
        destinos.append(roles.EQUIPO)
        for uno, otro in ((roles.CLIENTE, roles.EQUIPO), (roles.EQUIPO, roles.CLIENTE)):
            grafo.add_conditional_edges(uno, si_cambio_a(otro), [otro, END])
    else:
        grafo.add_edge(roles.CLIENTE, END)
    grafo.add_conditional_edges("portero", quien_atiende, destinos)
    return grafo.compile(name="frosty")


def frosty():
    """La fábrica que lee langgraph.json: un grafo nuevo por corrida, porque
    las tools quedan atadas al contacto y al turno."""
    _exigir_base_local()
    return construir_completo(_quien_escribe(), TurnContext())
