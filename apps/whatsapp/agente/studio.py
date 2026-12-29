"""El grafo completo de Frosty para `langgraph dev`: verlo y probarlo.

    portero -> clientes | equipo (memoria -> recepcion -> áreas)
                  ^-- paso --^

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
from langchain_core.messages import HumanMessage, RemoveMessage, ToolMessage  # noqa: E402
from langgraph.graph import END, START, MessagesState, StateGraph  # noqa: E402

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
        *antes, mensaje = state["messages"]
        if roles.rol_del_turno(contact) != roles.CLIENTE or not turno._es_conversacion_nueva(antes):
            return {}
        # Como en turno._un_turno: la nota va antes del mensaje
        return {
            "messages": [
                RemoveMessage(id=mensaje.id),
                HumanMessage(content=turno.NOTA_DEL_TURNO + "\n" + turno.presentacion(contact)),
                HumanMessage(content=mensaje.content),
            ]
        }

    def quien_atiende(state):
        return roles.rol_del_turno(contact)

    destino_de = {"pedir_como_cliente": roles.CLIENTE, "volver_al_equipo": roles.EQUIPO}

    def si_cambio_de(rol):
        def decidir(state):
            return "paso" if turn.nuevo_rol not in (None, rol) else END

        return decidir

    def paso(state):
        """Le entrega el mensaje al otro agente, una sola vez por mensaje.

        En producción cada agente tiene su hilo y al otro le llega el mensaje
        limpio (turno.run_turn). Aquí comparten uno, y lo que devolvió la tool
        de pase le dice a quien lo lea que se calle: se cambia por lo contrario.
        """
        pase = ultimo_pase(state)
        aviso = "Te toca a ti: contesta este mensaje."
        nota = turno.presentacion(contact)
        ya_se_pidio = any(nota in str(m.content) for m in state["messages"])
        if destino_de[pase.name] == roles.CLIENTE and not ya_se_pidio:
            aviso += "\n" + nota
        return {"messages": [pase.model_copy(update={"content": aviso})]}

    def ultimo_pase(state):
        return next(
            m
            for m in reversed(state["messages"])
            if isinstance(m, ToolMessage) and m.name in destino_de
        )

    def a_quien_paso(state):
        # Se lee del hilo y no del turno: si se pausa aquí en Studio, al
        # reanudar el turno es otro
        turn.nuevo_rol, turn.puede_cambiar_de_rol = None, False
        return destino_de[ultimo_pase(state).name]

    # Studio pinta una casilla por cada campo de entrada: solo el mensaje, o
    # el texto acaba escrito en `area` y Frosty recibe un mensaje vacío
    grafo = StateGraph(EstadoEquipo, input_schema=MessagesState)
    grafo.add_node("portero", portero)
    grafo.add_node(roles.CLIENTE, turno.construir_agente(contact, turn, roles.CLIENTE))
    grafo.add_edge(START, "portero")
    destinos = [roles.CLIENTE]
    if roles.es_del_equipo(contact):
        grafo.add_node(roles.EQUIPO, turno.construir_agente(contact, turn, roles.EQUIPO))
        destinos.append(roles.EQUIPO)
        grafo.add_node("paso", paso)
        for rol in destinos:
            grafo.add_conditional_edges(rol, si_cambio_de(rol), ["paso", END])
        grafo.add_conditional_edges("paso", a_quien_paso, destinos)
    else:
        grafo.add_edge(roles.CLIENTE, END)
    grafo.add_conditional_edges("portero", quien_atiende, destinos)
    return grafo.compile(name="frosty")


def frosty():
    """La fábrica que lee langgraph.json: un grafo nuevo por corrida, porque
    las tools quedan atadas al contacto y al turno."""
    _exigir_base_local()
    return construir_completo(_quien_escribe(), TurnContext())
