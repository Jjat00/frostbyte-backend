"""El grafo de Frosty Equipo: quién atiende, cómo se pasan el mensaje y qué
tiene cada uno. El modelo sigue un guion: aquí se prueba el cableado, no lo
que decide (eso, en test_equipo_con_el_modelo)."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

from apps.whatsapp.agente import turno
from apps.whatsapp.agente.clientes.tools import TurnContext, build_tools
from apps.whatsapp.agente.equipo import areas, grafo, panel, recepcion
from apps.whatsapp.agente.roles import EQUIPO
from apps.whatsapp.models import AgentSettings, WhatsAppContact

JAIME = "573164277879"
CONTADORA = "573001112233"


class Guion(BaseChatModel):
    """Devuelve, en orden, lo que diga `pasos`, y anota con qué lo llamaron."""

    pasos: list
    vistas: list = []

    @property
    def _llm_type(self):
        return "guion"

    def bind_tools(self, tools, **kwargs):
        return self.bind(nombres=[t.name for t in tools])

    def _generate(self, messages, stop=None, run_manager=None, nombres=(), **kwargs):
        self.vistas.append((list(nombres), messages))
        paso = self.pasos.pop(0)
        if isinstance(paso, Exception):
            raise paso
        if isinstance(paso, str):
            mensaje = AIMessage(content=paso)
        else:
            mensaje = AIMessage(
                content="",
                tool_calls=[
                    {"name": n, "args": a, "id": f"c{len(self.vistas)}-{i}"}
                    for i, (n, a) in enumerate(paso)
                ],
            )
        return ChatResult(generations=[ChatGeneration(message=mensaje)])


@override_settings(OPENAI_API_KEY="x", ANTHROPIC_API_KEY="x", WHATSAPP_AGENT_FALLBACK_MODEL="")
class GrafoBase(TestCase):
    def setUp(self):
        config = AgentSettings.load()
        config.owner_phones = JAIME
        config.bookkeeping_phones = f"{JAIME},{CONTADORA}"
        config.save()
        self.jaime = WhatsAppContact.objects.create(phone=JAIME)
        self.contadora = WhatsAppContact.objects.create(phone=CONTADORA)
        self.memoria = InMemorySaver()
        self.enterContext(
            patch.object(turno, "get_checkpointer", side_effect=lambda: self.memoria)
        )
        # Las tools corren en otro hilo, que es otra conexión: dentro de la
        # transacción de la prueba se quedaría esperando a esta
        self.enterContext(
            patch(
                "langgraph.prebuilt.tool_node.get_executor_for_config",
                lambda config: nullcontext(SimpleNamespace(map=map)),
            )
        )
        self.elegidas = []
        self.enterContext(patch.object(recepcion, "elegir_area", side_effect=self._elegir))
        self.anteriores = []

    def _elegir(self, texto, contexto, abiertas, anterior=""):
        self.anteriores.append((texto, anterior))
        return self.elegidas.pop(0)

    def correr(self, texto, area, *pasos, contact=None):
        self.elegidas.append(area)
        modelo = Guion(pasos=list(pasos), vistas=[])
        with patch.object(turno, "modelo_principal", return_value=modelo):
            resultado = turno.run_turn(contact or self.jaime, texto)
        self.assertEqual(modelo.pasos, [], "sobraron pasos del guion")
        return resultado, modelo.vistas


class PasesTests(GrafoBase):
    def test_atiende_solo_el_area_elegida(self):
        turno_, vistas = self.correr("cuánto vendimos hoy", "ventas", "Van $120.000")
        self.assertEqual(turno_.replies, ("Van $120.000",))
        self.assertEqual(len(vistas), 1)
        self.assertIn("panel_consultar", vistas[0][0])
        self.assertNotIn("panel_hacer", vistas[0][0])
        self.assertFalse(turno_.mutated)

    def test_un_mensaje_de_dos_areas_lo_atienden_las_dos(self):
        turno_, vistas = self.correr(
            "qué temas hay de sticker y cuánto vendimos",
            "ajustes",
            [("listar_stickers", {})],
            [("pasar_a", {"area": "ventas"})],
            "Todo junto",
        )
        self.assertEqual(turno_.replies, ("Todo junto",))
        # La segunda ve lo que la primera ya hizo
        hecho = [m.name for m in vistas[2][1] if isinstance(m, ToolMessage)]
        self.assertEqual(hecho, ["listar_stickers", "pasar_a"])
        # Y el hilo quedó una sola vez, en orden
        ids = [m.id for m in turno_.added]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(sum(isinstance(m, HumanMessage) for m in turno_.added), 2)

    def test_no_se_devuelven_el_mensaje(self):
        turno_, vistas = self.correr(
            "algo",
            "carta",
            [("pasar_a", {"area": "local"})],
            [("pasar_a", {"area": "carta"})],
            "Contesto yo",
        )
        self.assertEqual(turno_.replies, ("Contesto yo",))
        self.assertIn("ya tuvo este mensaje", vistas[2][1][-1].content)

    # Dos tools a la vez son dos nodos en paralelo: hilos aparte, que no pueden
    # leer la configuración sin guardar de esta transacción
    @patch("apps.whatsapp.agente.clientes.tools.es_dueno", lambda contact: True)
    def test_lo_que_se_llamo_junto_con_el_pase_no_se_pierde(self):
        turno_, vistas = self.correr(
            "algo",
            "ajustes",
            [("listar_stickers", {}), ("pasar_a", {"area": "carta"})],
            "Listo",
        )
        self.assertEqual(len([m for m in turno_.added if isinstance(m, ToolMessage)]), 2)

    def test_el_turno_siguiente_recuerda_el_area_y_el_hilo(self):
        self.correr("apaga el mango", "carta", "¿El biche o el normal?")
        _, vistas = self.correr("el biche", "carta", "Hecho")
        self.assertEqual(self.anteriores[1], ("el biche", "carta"))
        textos = [m.text for m in vistas[0][1]]
        self.assertIn("apaga el mango", textos)
        self.assertIn("¿El biche o el normal?", textos)

    def test_descartar_el_turno_deja_el_hilo_como_estaba(self):
        self.correr("hola", "carta", "Qué hubo")
        turno_, _ = self.correr(
            "otra", "carta", [("pasar_a", {"area": "ventas"})], "Respuesta"
        )
        turno.discard_turn(
            self.jaime, turno_.message_ids, turno_.previous, turno_.after, turno_.corte, turno_.rol
        )
        _, vistas = self.correr("final", "carta", "Ok")
        textos = [m.text for m in vistas[0][1]]
        self.assertIn("Qué hubo", textos)
        self.assertNotIn("otra", textos)
        self.assertNotIn("Respuesta", textos)

    def test_descartar_devuelve_tambien_el_area(self):
        self.correr("hola", "carta", "Qué hubo")
        t, _ = self.correr("cuánto va", "ventas", "Van $0")
        turno.discard_turn(
            self.jaime, t.message_ids, t.previous, t.after, t.corte, t.rol, t.area, t.hilo
        )
        self.correr("sí", "carta", "Ok")
        self.assertEqual(self.anteriores[-1], ("sí", "carta"))

    def test_si_se_cae_a_la_mitad_el_reintento_sabe_lo_que_ya_se_hizo(self):
        """El especialista alcanzó a hacer algo y el modelo falló después: si
        no quedara en el hilo, el reintento lo haría dos veces."""
        with self.assertRaises(RuntimeError):
            self.correr(
                "qué temas hay y cuánto va",
                "ajustes",
                [("listar_stickers", {})],
                [("pasar_a", {"area": "ventas"})],
                [("panel_consultar", {"ruta": "orders/stats/"})],
                RuntimeError("se cayó el modelo"),
            )
        _, vistas = self.correr("sigues?", "ventas", "Sí")
        hecho = [m.name for m in vistas[0][1] if isinstance(m, ToolMessage)]
        self.assertEqual(hecho, ["listar_stickers", "pasar_a", "panel_consultar"])

    def test_una_llamada_sin_respuesta_no_dana_el_hilo(self):
        self.correr("hola", "carta", "Qué hubo")
        agente = turno._build_agent(self.jaime, TurnContext(), EQUIPO)
        config = {"configurable": {"thread_id": f"wa:equipo:{JAIME}"}}
        huerfana = AIMessage(
            content="", tool_calls=[{"name": "anotar_gasto", "args": {}, "id": "h1"}]
        )
        turno._escribir_en_el_hilo(agente, config, [huerfana, HumanMessage("y?")])
        _, vistas = self.correr("quedó?", "carta", "Miro")
        mensajes = vistas[0][1]
        donde = next(i for i, m in enumerate(mensajes) if getattr(m, "tool_calls", None))
        self.assertEqual(mensajes[donde + 1].tool_call_id, "h1")
        self.assertIn("no se sabe", mensajes[donde + 1].content)

    def test_quien_deja_de_ser_dueno_no_sigue_viendo_su_hilo(self):
        self.correr("cuánto vendimos", "ventas", "Van $900.000")
        config = AgentSettings.load()
        config.owner_phones = CONTADORA
        config.save()
        _, vistas = self.correr("anota 20 mil de hielo", "cuentas", "Listo")
        self.assertNotIn("900.000", " ".join(m.text for m in vistas[0][1]))

    def test_sigue_un_hilo_del_agente_de_antes(self):
        """Los hilos en producción los escribió el agente único: el grafo los
        tiene que leer, continuar y poder deshacer."""
        from langchain.agents import create_agent

        viejo = create_agent(
            model=Guion(pasos=["De antes"], vistas=[]), tools=[], checkpointer=self.memoria
        )
        config = {"configurable": {"thread_id": f"wa:equipo:{JAIME}"}}
        viejo.invoke({"messages": [{"role": "user", "content": "mensaje viejo"}]}, config=config)
        turno.record_messages(self.jaime, [("user", "mientras tanto")], rol=EQUIPO)
        turno_, vistas = self.correr("nuevo", "carta", "Hola")
        textos = [m.text for m in vistas[0][1]]
        for texto in ("mensaje viejo", "De antes", "mientras tanto", "nuevo"):
            self.assertIn(texto, textos)
        turno.discard_turn(
            self.jaime, turno_.message_ids, turno_.previous, turno_.after, turno_.corte, turno_.rol
        )
        self.assertEqual(turno.ultimo_del_cliente(self.jaime, EQUIPO), "mientras tanto")

    def test_el_resumen_borra_de_verdad_lo_viejo(self):
        for n in range(6):
            self.correr(f"mensaje {n} " + "bla " * 400, "carta", "ok")
        with self.settings(WHATSAPP_SUMMARY_TRIGGER_TOKENS=500, WHATSAPP_SUMMARY_KEEP_MESSAGES=2):
            with patch.object(turno._ResumenEnEspanol, "_create_summary", return_value="RESUMEN"):
                _, vistas = self.correr("último", "carta", "ok")
        textos = " ".join(m.text for m in vistas[0][1])
        self.assertIn("RESUMEN", textos)
        self.assertNotIn("mensaje 0", textos)

    def test_pedir_como_cliente_corta_y_atiende_clientes(self):
        turno_, vistas = self.correr(
            "mándame un lulo", "carta", [("pedir_como_cliente", {})], "¿Domicilio o recoges?"
        )
        self.assertEqual(turno_.replies, ("¿Domicilio o recoges?",))
        self.assertIn("crear_pedido", vistas[1][0])
        self.assertNotIn("pasar_a", vistas[1][0])


class AreasTests(GrafoBase):
    def nombres(self, contact, area):
        turn = TurnContext("1", "w")
        disponibles = {t.name: t for t in build_tools(contact, turn, EQUIPO)}
        una = next(a for a in areas.AREAS if a.nombre == area)
        return {t.name for t in areas.tools_del_area(una, contact, turn, disponibles)}

    def test_cada_quien_ve_solo_sus_areas(self):
        config = AgentSettings.load()
        self.assertEqual(len(areas.areas_de(self.jaime, config)), len(areas.AREAS))
        nombres = {a.nombre for a in areas.areas_de(self.contadora, config)}
        self.assertEqual(nombres & {"carta", "ventas", "local", "ajustes"}, set())
        self.assertIn("cuentas", nombres)
        tools = self.nombres(self.contadora, "cuentas")
        self.assertIn("anotar_gasto", tools)
        self.assertFalse({n for n in tools if n.startswith("panel_")})

    def test_ninguna_tool_del_equipo_quedo_sin_area(self):
        turn = TurnContext("1", "w")
        repartidas = set().union(*(self.nombres(self.jaime, a.nombre) for a in areas.AREAS))
        self.assertEqual({t.name for t in build_tools(self.jaime, turn, EQUIPO)} - repartidas, set())

    def test_ningun_area_se_acerca_a_treinta_tools(self):
        for area in areas.AREAS:
            with self.subTest(area=area.nombre):
                self.assertLess(len(self.nombres(self.jaime, area.nombre)), 25)

    def test_el_prompt_de_cada_area_trae_solo_lo_suyo(self):
        for area in areas.AREAS:
            prompt = turno.build_system_prompt(self.jaime, TurnContext(), EQUIPO, area.nombre)
            with self.subTest(area=area.nombre):
                self.assertIn(f"TU ÁREA ES {area.nombre.upper()}", prompt)
                self.assertEqual("LA CARTA POR CHAT" in prompt, area.nombre == "carta")
                self.assertEqual("ANOTAR GASTOS" in prompt, area.nombre == "cuentas")
                self.assertNotIn("{area}", prompt)

    def test_un_area_no_llega_a_las_rutas_de_otra(self):
        tools = {
            t.name: t for t in panel.build_admin_tools(self.jaime, TurnContext(), "cuentas")
        }
        r = tools["panel_hacer"].invoke(
            {"metodo": "PATCH", "ruta": "orders/store-settings/", "datos": {}, "resumen": "x"}
        )
        self.assertIn(panel.NEGADA, r)


class RecepcionTests(TestCase):
    TODAS = areas.AREAS

    def elegir(self, respuesta, anterior="", abiertas=None):
        with patch("apps.whatsapp.canal.media._openai_client") as cliente:
            crear = cliente.return_value.with_options.return_value.chat.completions.create
            if isinstance(respuesta, Exception):
                crear.side_effect = respuesta
            else:
                crear.return_value.choices[0].message.content = respuesta
            return recepcion.elegir_area("hola", "", abiertas or self.TODAS, anterior), crear

    def test_lee_el_area(self):
        self.assertEqual(self.elegir("Ventas.")[0], "ventas")

    def test_si_falla_o_dice_otra_cosa_sigue_la_de_antes(self):
        for respuesta in (RuntimeError("sin red"), "no sé", ""):
            self.assertEqual(self.elegir(respuesta, "local")[0], "local")
            self.assertEqual(self.elegir(respuesta)[0], "carta")

    def test_con_una_sola_area_no_pregunta(self):
        area, crear = self.elegir("ventas", abiertas=self.TODAS[2:3])
        self.assertEqual(area, "cuentas")
        crear.assert_not_called()


class MudanzaTests(TestCase):
    def test_todo_lo_que_se_importa_de_whatsapp_existe(self):
        """También lo que se importa dentro de una función, que solo fallaría
        el día que se use."""
        import ast
        import importlib
        from pathlib import Path

        for archivo in Path("apps").rglob("*.py"):
            for nodo in ast.walk(ast.parse(archivo.read_text())):
                if not isinstance(nodo, ast.ImportFrom) or nodo.level:
                    continue
                if not (nodo.module or "").startswith("apps.whatsapp"):
                    continue
                if nodo.module.endswith("studio"):
                    continue
                with self.subTest(archivo=str(archivo), modulo=nodo.module):
                    modulo = importlib.import_module(nodo.module)
                    for alias in nodo.names:
                        if not hasattr(modulo, alias.name):
                            importlib.import_module(f"{nodo.module}.{alias.name}")
