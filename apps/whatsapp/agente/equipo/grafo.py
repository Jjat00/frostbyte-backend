"""El grafo de Frosty Equipo.

    memoria -> recepcion -> carta | ventas | cuentas | local | sanidad | ajustes
                              ^__________ pasar_a __________^

- memoria: resume el hilo si se hizo largo. Es un nodo y no un middleware de
  cada especialista porque el resumen BORRA mensajes, y lo que un subgrafo
  borra no se borra en el grafo de afuera: volverían todos.
- recepcion: elige el área con el modelo barato (recepcion.py).
- cada área: un create_agent con sus tools y sus reglas (areas.py).
- pasar_a: si el mensaje (o una parte) es de otra área, el especialista se la
  pasa y el siguiente sigue en el mismo hilo, viendo lo que ya se hizo. "Apaga
  el mango y anota 20 mil de hielo" lo atienden dos y sale una respuesta.

Se comparte el hilo entero entre especialistas: lo que más falla al partir un
agente en varios es el contexto que se pierde al pasar de uno a otro.

Para verlo dibujado y probarlo paso a paso: `langgraph dev` (agente/studio.py).
"""

from typing import Annotated, Literal

from langchain.agents import AgentState, create_agent
from langchain.agents.middleware import before_model
from langchain.tools import ToolRuntime
from langchain_core.messages import AnyMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command
from typing_extensions import TypedDict

from apps.whatsapp.agente.equipo import recepcion
from apps.whatsapp.agente.equipo.areas import areas_de, tools_del_area


def _ultimo(_, nuevo):
    return nuevo


class EstadoEquipo(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    # Quién tiene el mensaje. Queda guardada: un "sí" del turno siguiente
    # vuelve a la misma área
    area: Annotated[str, _ultimo]
    # Las que ya lo tuvieron en este turno: no se devuelve, o darían vueltas
    visitadas: Annotated[list, _ultimo]


class EstadoArea(AgentState):
    area: Annotated[str, _ultimo]
    visitadas: Annotated[list, _ultimo]


def _pasar_a(otras):
    Destino = Literal[tuple(area.nombre for area in otras)]

    @tool
    def pasar_a(area: Destino, runtime: ToolRuntime) -> Command:
        """Le pasa este mensaje a otra área, que sigue en este mismo chat y ve
        todo lo que ya hiciste. Úsala cuando lo que falta es de ella, después
        de terminar lo tuyo, y no escribas nada: contesta ella.

        Args:
            area: a cuál
        """
        visitadas = runtime.state.get("visitadas") or []
        if area in visitadas:
            aviso = f"El área {area} ya tuvo este mensaje. Contesta tú con lo que hay."
            return Command(
                update={"messages": [ToolMessage(aviso, tool_call_id=runtime.tool_call_id)]}
            )
        aviso = f"Sigue el área {area}: haz lo que falta y contesta por todo lo hecho."
        return Command(
            update={
                "messages": [ToolMessage(aviso, tool_call_id=runtime.tool_call_id)],
                "area": area,
                "visitadas": [*visitadas, area],
            }
        )

    return pasar_a


def _cortar_si_paso(nombre):
    """Termina al especialista en cuanto le pasó el mensaje a otro."""

    @before_model(can_jump_to=["end"], state_schema=EstadoArea)
    def cortar_si_paso(state, runtime):
        return {"jump_to": "end"} if state.get("area") != nombre else None

    return cortar_si_paso


def _lo_que_escribio(messages):
    """(índice, texto) del mensaje de este turno, sin la nota del sistema."""
    from apps.whatsapp.agente.turno import NOTA_DEL_TURNO

    for indice in range(len(messages) - 1, -1, -1):
        mensaje = messages[indice]
        texto = mensaje.text if isinstance(mensaje, HumanMessage) else ""
        if texto and not texto.startswith(NOTA_DEL_TURNO):
            return indice, texto
    return 0, ""


def construir(contact, turn=None, checkpointer=None):
    """El grafo de Frosty Equipo para una persona, con las áreas que se le abren."""
    from apps.whatsapp.agente import turno
    from apps.whatsapp.agente.clientes.tools import build_tools
    from apps.whatsapp.agente.roles import EQUIPO
    from apps.whatsapp.models import AgentSettings

    areas = areas_de(contact, AgentSettings.load())
    disponibles = {t.name: t for t in build_tools(contact, turn, EQUIPO)}
    resumen = turno._summarization_middleware()
    modelo = turno.modelo_principal()

    def memoria(state, runtime):
        return resumen.before_model(state, runtime)

    def recibir(state):
        indice, texto = _lo_que_escribio(state["messages"])
        if turn is not None:
            turn.mensaje = texto
            turn.dijimos = turno._lo_ultimo_que_dijimos(state["messages"][:indice])
        contexto = turno._lo_que_se_hablo(state["messages"][:indice])
        area = recepcion.elegir_area(texto, contexto, areas, state.get("area") or "")
        return {"area": area, "visitadas": [area]}

    def quien_sigue(state):
        return state["area"]

    grafo = StateGraph(EstadoEquipo)
    grafo.add_node("memoria", memoria)
    grafo.add_node("recepcion", recibir)
    grafo.add_edge(START, "memoria")
    grafo.add_edge("memoria", "recepcion")
    nombres = [area.nombre for area in areas]
    grafo.add_conditional_edges("recepcion", quien_sigue, nombres)
    for area in areas:
        otras = [otra for otra in areas if otra is not area]
        tools = tools_del_area(area, contact, turn, disponibles)
        if otras:
            tools.append(_pasar_a(otras))
        especialista = create_agent(
            model=modelo,
            tools=tools,
            system_prompt=turno.build_system_prompt(contact, turn, EQUIPO, area.nombre),
            middleware=[_cortar_si_paso(area.nombre), *turno.middleware_del_modelo(turn)],
            state_schema=EstadoArea,
            # Guarda cada paso con el checkpointer de afuera: si el turno se cae
            # a la mitad, turno._retomar_hilo recupera de ahí lo ya hecho
            name=area.nombre,
        )
        grafo.add_node(area.nombre, especialista)

        def despues(state, nombre=area.nombre):
            siguiente = state.get("area")
            return siguiente if siguiente in nombres and siguiente != nombre else END

        grafo.add_conditional_edges(
            area.nombre, despues, [*(otra.nombre for otra in otras), END]
        )
    return grafo.compile(checkpointer=checkpointer, name="frosty_equipo")
