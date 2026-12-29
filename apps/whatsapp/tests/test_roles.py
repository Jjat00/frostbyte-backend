"""Quién escribe y qué puede tocar (roles.py).

Invariantes de seguridad: un cliente nunca tiene en las manos una tool del
equipo, y si por un error futuro la tuviera, la tool se niega sola.
"""

import re
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.business.models import Business
from apps.expenses.models import ExpenseCategory, OperationalExpense
from apps.products.models import Category, Product, ProductVariant

from apps.whatsapp.agente.turno import AgentTurn, _thread_id, build_system_prompt, run_turn
from apps.whatsapp.models import AgentSettings, WhatsAppContact
from apps.whatsapp.agente.roles import CLIENTE as CLIENTE_ROL
from apps.whatsapp.agente.roles import EQUIPO, NEGADO, pasar_a_cliente, rol_del_turno, rol_efectivo
from apps.whatsapp.agente.clientes.tools import TurnContext, build_tools

JAIME = "573164277879"
SOCIO = "573182371257"
EMPLEADA = "573001112233"
CLIENTE = "573009998877"
OCULTO = "CO.abc123"

# Las que ya sabemos que son del equipo; el test también calcula el conjunto
# a partir de las listas, para que una tool nueva quede cubierta sin tocarlo.
CONOCIDAS = {
    "guardar_sticker",
    "listar_stickers",
    "actualizar_sticker",
    "quitar_sticker",
    "ajustar_tono",
    "buscar_en_carta",
    "activar_producto",
    "cambiar_precio",
    "crear_producto",
    "deshacer_cambio_carta",
    "anotar_gasto",
    "anotar_compra",
    "buscar_insumo",
    "ultimos_anotados",
    "anular_anotado",
}


class RolesBase(TestCase):
    def setUp(self):
        self.frostbyte, _ = Business.objects.get_or_create(
            slug="frostbyte", defaults={"name": "Frostbyte"}
        )
        self.granizados = Category.objects.create(name="Granizados", business=self.frostbyte)
        self.mango = Product.objects.create(
            name="Mango Biche", description="x", category=self.granizados
        )
        ProductVariant.objects.create(product=self.mango, name="Grande", sku="MB-G", price=12000)
        ExpenseCategory.objects.get_or_create(slug="utilities", defaults={"name": "Servicios"})
        config = AgentSettings.load()
        config.owner_phones = f"{JAIME},{SOCIO}"
        config.bookkeeping_phones = f"{JAIME},{EMPLEADA}"
        config.stickers_enabled = True
        config.product_photos_enabled = True
        config.quick_replies_enabled = True
        config.reactions_enabled = True
        config.save()
        self.jaime = WhatsAppContact.objects.create(phone=JAIME)
        self.socio = WhatsAppContact.objects.create(phone=SOCIO)
        self.empleada = WhatsAppContact.objects.create(phone=EMPLEADA)
        self.cliente = WhatsAppContact.objects.create(phone=CLIENTE)
        # Un cliente con el número oculto que además dio el celular del dueño
        self.oculto = WhatsAppContact.objects.create(phone=OCULTO, contact_phone=JAIME)

    def _nombres(self, contact, turn=None, rol=None):
        return {t.name for t in build_tools(contact, turn, rol)}

    def _del_equipo(self):
        """Lo que tiene el equipo y no tiene un cliente, con y sin turno."""
        turn = TurnContext(phone_number_id="pn1", message_id="wamid.1")
        cliente = self._nombres(self.cliente, turn) | self._nombres(self.cliente)
        equipo = set()
        for contact in (self.jaime, self.socio, self.empleada):
            equipo |= self._nombres(contact, turn) | self._nombres(contact)
        return equipo - cliente


class UnClienteNoTieneToolsDelEquipoTests(RolesBase):
    def test_el_conjunto_del_equipo_cubre_las_conocidas(self):
        self.assertTrue(CONOCIDAS <= self._del_equipo())

    def test_ni_un_cliente_ni_un_numero_oculto_reciben_tools_del_equipo(self):
        del_equipo = self._del_equipo()
        turn = TurnContext(phone_number_id="pn1", message_id="wamid.1")
        for contact in (self.cliente, self.oculto):
            for t in (turn, None):
                with self.subTest(contact=contact.phone, turno=t is not None):
                    self.assertFalse(self._nombres(contact, t) & del_equipo)

    def test_la_empleada_no_recibe_las_del_dueno(self):
        nombres = self._nombres(self.empleada)
        self.assertNotIn("cambiar_precio", nombres)
        self.assertNotIn("ajustar_tono", nombres)
        self.assertIn("anotar_gasto", nombres)


class CadaToolDelEquipoVuelveAMirarElNumeroTests(RolesBase):
    """La tool se arma para un número con permiso y se le quita el permiso
    antes de llamarla: es lo que pasaría si un error de la lista de tools le
    entregara a un cliente lo del equipo."""

    def _quitar_permisos(self):
        config = AgentSettings.load()
        config.owner_phones = ""
        config.bookkeeping_phones = ""
        config.save()

    def test_cambiar_precio_se_niega(self):
        tools = {t.name: t for t in build_tools(self.jaime)}
        variante = self.mango.variants.get()
        self._quitar_permisos()
        salida = tools["cambiar_precio"].invoke({"tamano_id": variante.pk, "precio": 1000})
        self.assertEqual(salida, NEGADO)
        variante.refresh_from_db()
        self.assertEqual(variante.price, 12000)

    def test_anotar_gasto_se_niega(self):
        tools = {t.name: t for t in build_tools(self.jaime)}
        self._quitar_permisos()
        salida = tools["anotar_gasto"].invoke(
            {"descripcion": "internet", "monto": 40000, "categoria": "utilities"}
        )
        self.assertEqual(salida, NEGADO)
        self.assertFalse(OperationalExpense.objects.exists())

    def test_todas_las_del_equipo_se_niegan(self):
        """Ninguna tool del equipo llega a su código sin permiso, con los
        argumentos que sea: se niega antes de mirarlos."""
        del_equipo = self._del_equipo()
        tools = [t for t in build_tools(self.jaime) if t.name in del_equipo]
        self.assertTrue(tools)
        self._quitar_permisos()
        for herramienta in tools:
            with self.subTest(tool=herramienta.name):
                self.assertEqual(herramienta.func(), NEGADO)

    def test_con_permiso_la_tool_funciona_igual(self):
        tools = {t.name: t for t in build_tools(self.jaime)}
        salida = tools["buscar_en_carta"].invoke({"texto": "mango"})
        self.assertIn("Mango Biche", salida)

    def test_el_permiso_es_el_de_cada_lista(self):
        """El socio es dueño pero no anota gastos: si alguien le pasara la tool
        de gastos, se niega aunque sí sea del equipo."""
        tools = {t.name: t for t in build_tools(self.jaime)}
        anotar = tools["anotar_gasto"]
        config = AgentSettings.load()
        config.bookkeeping_phones = EMPLEADA
        config.save()
        salida = anotar.invoke(
            {"descripcion": "internet", "monto": 40000, "categoria": "utilities"}
        )
        self.assertEqual(salida, NEGADO)


class PorteroTests(RolesBase):
    """Con qué agente habla cada número (roles.rol_del_turno)."""

    def test_cada_numero_va_a_su_agente(self):
        self.assertEqual(rol_del_turno(self.cliente), CLIENTE_ROL)
        self.assertEqual(rol_del_turno(self.oculto), CLIENTE_ROL)
        self.assertEqual(rol_del_turno(self.jaime), EQUIPO)
        self.assertEqual(rol_del_turno(self.socio), EQUIPO)
        self.assertEqual(rol_del_turno(self.empleada), EQUIPO)

    def test_el_equipo_en_modo_cliente_va_a_clientes_hasta_que_caduca(self):
        self.jaime.client_mode_until = timezone.now() + timedelta(minutes=5)
        self.assertEqual(rol_del_turno(self.jaime), CLIENTE_ROL)
        self.jaime.client_mode_until = timezone.now() - timedelta(minutes=5)
        self.assertEqual(rol_del_turno(self.jaime), EQUIPO)

    def test_un_cliente_nunca_llega_al_equipo(self):
        """Ni con el modo guardado, ni pidiéndolo quien llama."""
        self.cliente.client_mode_until = timezone.now() - timedelta(minutes=5)
        self.assertEqual(rol_del_turno(self.cliente), CLIENTE_ROL)
        for contact in (self.cliente, self.oculto):
            self.assertEqual(rol_efectivo(contact, EQUIPO), CLIENTE_ROL)
            self.assertFalse(
                {"cambiar_precio", "anotar_gasto", "pedir_como_cliente"}
                & self._nombres(contact, rol=EQUIPO)
            )
            self.assertNotIn("ES EL DUEÑO", build_system_prompt(contact, rol=EQUIPO))
            self.assertEqual(_thread_id(contact, EQUIPO), f"wa:{contact.phone}")

    def test_pasar_a_cliente_no_le_hace_nada_a_un_cliente(self):
        pasar_a_cliente(self.cliente)
        self.cliente.refresh_from_db()
        self.assertIsNone(self.cliente.client_mode_until)

    def test_cada_agente_tiene_su_hilo(self):
        """Los clientes conservan el hilo de siempre; el equipo estrena uno."""
        self.assertEqual(_thread_id(self.cliente), f"wa:{CLIENTE}")
        self.assertEqual(_thread_id(self.jaime), f"wa:equipo:{JAIME}")
        self.assertEqual(_thread_id(self.jaime, CLIENTE_ROL), f"wa:{JAIME}")
        pasar_a_cliente(self.jaime)
        self.assertEqual(_thread_id(self.jaime), f"wa:{JAIME}")


class CadaAgenteTieneLoSuyoTests(RolesBase):
    def setUp(self):
        super().setUp()
        self.turn = TurnContext(phone_number_id="pn1", message_id="wamid.1")

    def test_el_equipo_no_toma_pedidos(self):
        nombres = self._nombres(self.jaime, self.turn)
        for nombre in ("crear_pedido", "cotizar_pedido", "cancelar_pedido", "enviar_botones",
                       "consultar_estado_tienda", "solicitar_humano"):
            self.assertNotIn(nombre, nombres)
        for nombre in ("pedir_como_cliente", "buscar_producto", "cambiar_precio", "anotar_gasto"):
            self.assertIn(nombre, nombres)

    def test_el_prompt_del_equipo_no_lleva_las_reglas_de_venta(self):
        equipo = build_system_prompt(self.jaime, self.turn)
        self.assertNotIn("REGLAS DE ORO", equipo)
        self.assertNotIn("CANCELAR\" ES PAGAR", equipo)
        self.assertIn("LA CARTA POR CHAT", equipo)
        self.assertIn("ANOTAR GASTOS", equipo)
        sin_rutas = re.sub(r"\{(pk|slug|item_id)\}|lista de \{.*\}", "", equipo)
        self.assertNotIn("{", sin_rutas, "quedó un placeholder")
        cliente = build_system_prompt(self.cliente, self.turn)
        self.assertIn("REGLAS DE ORO", cliente)
        for marca in ("ES EL DUEÑO", "LA CARTA POR CHAT", "ANOTAR GASTOS", "DEL EQUIPO de Frostbyte"):
            self.assertNotIn(marca, cliente)

    def test_quien_solo_anota_gastos_no_ve_la_carta(self):
        prompt = build_system_prompt(self.empleada, self.turn)
        self.assertIn("ANOTAR GASTOS", prompt)
        self.assertNotIn("LA CARTA POR CHAT", prompt)
        self.assertNotIn("ES EL DUEÑO", prompt)

    def test_el_dueno_como_cliente_tiene_lo_de_un_cliente_y_la_puerta_de_vuelta(self):
        nombres = self._nombres(self.jaime, self.turn, rol=CLIENTE_ROL)
        self.assertEqual(
            nombres - {"volver_al_equipo"},
            self._nombres(self.cliente, self.turn),
        )
        self.assertIn("volver_al_equipo", nombres)
        prompt = build_system_prompt(self.jaime, self.turn, CLIENTE_ROL)
        self.assertIn("DEL EQUIPO de Frostbyte", prompt)
        self.assertNotIn("LA CARTA POR CHAT", prompt)

    def test_un_cliente_no_tiene_la_puerta_al_equipo(self):
        self.assertNotIn("volver_al_equipo", self._nombres(self.cliente, self.turn))
        self.assertNotIn("volver_al_equipo", self._nombres(self.oculto, self.turn))


class PasarDeUnAgenteAlOtroTests(RolesBase):
    def test_pedir_como_cliente_cambia_el_modo_y_avisa_al_turno(self):
        turn = TurnContext(phone_number_id="pn1", message_id="wamid.1")
        tools = {t.name: t for t in build_tools(self.jaime, turn)}
        tools["pedir_como_cliente"].invoke({})
        self.assertEqual(turn.nuevo_rol, CLIENTE_ROL)
        self.jaime.refresh_from_db()
        self.assertEqual(rol_del_turno(self.jaime), CLIENTE_ROL)

        turn = TurnContext(phone_number_id="pn1", message_id="wamid.2")
        tools = {t.name: t for t in build_tools(self.jaime, turn)}
        tools["volver_al_equipo"].invoke({})
        self.assertEqual(turn.nuevo_rol, EQUIPO)
        self.jaime.refresh_from_db()
        self.assertEqual(rol_del_turno(self.jaime), EQUIPO)

    def test_la_puerta_de_vuelta_se_niega_sin_permiso(self):
        pasar_a_cliente(self.jaime)
        turn = TurnContext(phone_number_id="pn1", message_id="wamid.1")
        volver = {t.name: t for t in build_tools(self.jaime, turn)}["volver_al_equipo"]
        config = AgentSettings.load()
        config.owner_phones = ""
        config.bookkeeping_phones = ""
        config.save()
        self.assertEqual(volver.invoke({}), NEGADO)
        self.assertIsNone(turn.nuevo_rol)

    def _turno(self, rol, ids=("m1",)):
        return AgentTurn(replies=(f"habla {rol}",), message_ids=ids, mutated=False, rol=rol)

    def test_el_mismo_mensaje_lo_atiende_el_otro_agente_una_vez(self):
        llamadas = []

        def falso(contact, texto, rol, turn_ctx):
            llamadas.append((rol, texto, turn_ctx.puede_cambiar_de_rol))
            # Los dos piden cambiar: el segundo no debe tener efecto
            turn_ctx.nuevo_rol = CLIENTE_ROL if rol == EQUIPO else EQUIPO
            return self._turno(rol)

        with patch("apps.whatsapp.agente.turno._un_turno", side_effect=falso), patch(
            "apps.whatsapp.agente.turno.sticker_urge", return_value=None
        ):
            turno = run_turn(self.jaime, "mándame dos granizados", "pn1", "wamid.1")
        self.assertEqual(
            llamadas,
            [(EQUIPO, "mándame dos granizados", True), (CLIENTE_ROL, "mándame dos granizados", False)],
        )
        self.assertEqual(turno.replies, ("habla cliente",))
        self.assertEqual(turno.rol, CLIENTE_ROL)
        self.assertTrue(turno.mutated, "el cambio de modo no se puede descartar")

    def test_sin_cambio_es_un_solo_turno_y_el_modo_cliente_se_renueva(self):
        self.jaime.client_mode_until = timezone.now() + timedelta(minutes=1)
        self.jaime.save()
        with patch(
            "apps.whatsapp.agente.turno._un_turno", side_effect=lambda c, t, rol, ctx: self._turno(rol)
        ) as un_turno, patch("apps.whatsapp.agente.turno.sticker_urge", return_value=None):
            turno = run_turn(self.jaime, "¿y el domicilio?", "pn1", "wamid.1")
        self.assertEqual(un_turno.call_count, 1)
        self.assertEqual(turno.rol, CLIENTE_ROL)
        self.jaime.refresh_from_db()
        self.assertGreater(self.jaime.client_mode_until, timezone.now() + timedelta(minutes=100))

    def test_el_aviso_de_escalada_va_al_hilo_del_equipo(self):
        from apps.whatsapp.agente.clientes.tools import _aviso_al_hilo_del_dueno

        with patch("apps.whatsapp.agente.turno.record_messages") as record:
            _aviso_al_hilo_del_dueno(JAIME, "🔔 Ana está esperando a una persona")
        self.assertEqual(record.call_args.kwargs.get("rol"), EQUIPO)


class LoQueCodexEncontroTests(RolesBase):
    """El paso de un agente al otro no duplica envíos, los avisos llegan a
    quien los va a contestar y el descarte borra en el hilo del turno."""

    def test_las_tools_de_paso_no_cortan_si_se_niegan(self):
        """El corte lo hace el middleware cuando el paso ocurre. Con
        return_direct, una negativa del custodio saldría tal cual al chat."""
        turn = TurnContext(phone_number_id="pn1", message_id="wamid.1")
        equipo = {t.name: t for t in build_tools(self.jaime, turn)}
        cliente = {t.name: t for t in build_tools(self.jaime, turn, CLIENTE_ROL)}
        self.assertFalse(equipo["pedir_como_cliente"].return_direct)
        self.assertFalse(cliente["volver_al_equipo"].return_direct)

    def test_tras_el_paso_no_sale_nada_mas_desde_el_primer_agente(self):
        self.mango.image_url = "https://r2.example/mango.png"
        self.mango.save()
        turn = TurnContext(phone_number_id="pn1", message_id="wamid.1")
        tools = {t.name: t for t in build_tools(self.jaime, turn)}
        tools["pedir_como_cliente"].invoke({})
        with patch("apps.whatsapp.agente.clientes.tools.kapso.send_image") as enviar:
            salida = tools["enviar_foto_producto"].invoke({"producto_slug": self.mango.slug})
        enviar.assert_not_called()
        self.assertIn("ya pasó al otro chat", salida)
        self.assertFalse(turn.posted)

    def test_el_segundo_agente_sabe_lo_que_ya_salio(self):
        textos = []

        def falso(contact, texto, rol, turn_ctx):
            textos.append(texto)
            if rol == EQUIPO:
                turn_ctx.enviados.append("la foto de Mango Biche")
                turn_ctx.nuevo_rol = CLIENTE_ROL
            return AgentTurn(replies=("ok",), message_ids=(), mutated=False, rol=rol)

        with patch("apps.whatsapp.agente.turno._un_turno", side_effect=falso), patch(
            "apps.whatsapp.agente.turno.sticker_urge", return_value=None
        ):
            run_turn(self.jaime, "muéstrame el mango y pídeme uno", "pn1", "wamid.1")
        self.assertEqual(textos[0], "muéstrame el mango y pídeme uno")
        self.assertIn("ya se le mandó la foto de Mango Biche", textos[1])
        self.assertTrue(textos[1].endswith("muéstrame el mango y pídeme uno"))

    def test_el_aviso_tambien_llega_al_dueno_que_esta_pidiendo(self):
        from apps.whatsapp.agente.clientes.tools import _aviso_al_hilo_del_dueno

        pasar_a_cliente(self.jaime)
        with patch("apps.whatsapp.agente.turno.record_messages") as record:
            _aviso_al_hilo_del_dueno(JAIME, "🔔 Ana está esperando a una persona")
        self.assertEqual(
            [c.kwargs.get("rol") for c in record.call_args_list], [EQUIPO, CLIENTE_ROL]
        )
        self.assertIn("aviso 🔔", build_system_prompt(
            self.jaime, TurnContext(phone_number_id="pn1", message_id="w"), CLIENTE_ROL
        ))

    def test_el_descarte_borra_en_el_hilo_del_turno_aunque_quiten_el_permiso(self):
        from apps.whatsapp.agente.turno import discard_turn

        config = AgentSettings.load()
        config.owner_phones = ""
        config.bookkeeping_phones = ""
        config.save()
        hilos = []

        class Falso:
            def get_state(self, cfg):
                hilos.append(cfg["configurable"]["thread_id"])

                class Estado:
                    values = {"messages": []}

                return Estado()

            def update_state(self, *a, **k):
                pass

        with patch("apps.whatsapp.agente.turno._build_agent", return_value=Falso()):
            discard_turn(self.jaime, ("m1",), rol=EQUIPO, hilo=f"wa:equipo:{JAIME}")
        self.assertEqual(hilos, [f"wa:equipo:{JAIME}"])


class ElPasoCortaElTurnoTests(RolesBase):
    def test_el_paso_junto_con_otra_tool_no_deja_volver_al_modelo(self):
        """Con return_direct solo, LangChain vuelve al modelo si en la misma
        tanda hay otra tool: el middleware lo corta igual."""
        from langchain.agents import create_agent
        from langchain_core.language_models.fake_chat_models import (
            FakeMessagesListChatModel,
        )
        from langchain_core.messages import AIMessage

        from apps.whatsapp.agente.turno import _cortar_tras_el_paso

        class Modelo(FakeMessagesListChatModel):
            def bind_tools(self, tools, **kwargs):
                return self

        from langchain_core.tools import tool

        # Tools sin base de datos: LangChain las corre en otros hilos, que en
        # un TestCase quedarían esperando la transacción del test
        turn = TurnContext(phone_number_id="", message_id="")

        @tool
        def pedir_como_cliente() -> str:
            """Pasa al otro agente."""
            turn.nuevo_rol = CLIENTE_ROL
            return "listo"

        @tool
        def buscar_producto(texto: str) -> str:
            """Busca."""
            return "Mango Biche"

        modelo = Modelo(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "pedir_como_cliente", "args": {}, "id": "c1"},
                        {"name": "buscar_producto", "args": {"texto": "mango"}, "id": "c2"},
                    ],
                ),
                AIMessage(content="NO DEBÍ PENSAR OTRA VEZ"),
            ]
        )
        grafo = create_agent(
            model=modelo,
            tools=[pedir_como_cliente, buscar_producto],
            middleware=[_cortar_tras_el_paso(turn)],
        )
        result = grafo.invoke({"messages": [("user", "pídeme un mango")]})
        self.assertEqual(turn.nuevo_rol, CLIENTE_ROL)
        self.assertNotIn(
            "NO DEBÍ PENSAR OTRA VEZ", [m.content for m in result["messages"]]
        )

    def test_el_aviso_relee_el_modo_dentro_del_lock(self):
        from apps.whatsapp.agente.clientes.tools import _aviso_al_hilo_del_dueno

        real = WhatsAppContact.objects.filter

        def filtro(*a, **k):
            qs = real(*a, **k)
            # Lo que había antes del lock: sin modo cliente. Mientras se
            # espera, el turno del dueño lo pasa a pedir.
            pasar_a_cliente(WhatsAppContact.objects.get(pk=self.jaime.pk))
            return qs

        with patch("apps.whatsapp.agente.turno.record_messages") as record, patch.object(
            WhatsAppContact.objects, "filter", side_effect=filtro
        ):
            _aviso_al_hilo_del_dueno(JAIME, "🔔 Ana está esperando a una persona")
        self.assertEqual(
            [c.kwargs.get("rol") for c in record.call_args_list], [EQUIPO, CLIENTE_ROL]
        )


class ElHiloSaleDelRolDeVerdadTests(RolesBase):
    def _agente_falso(self, hilos):
        from langchain_core.messages import AIMessage

        class Falso:
            def get_state(self, cfg, **kwargs):
                hilos.append(cfg["configurable"]["thread_id"])

                class Estado:
                    values = {"messages": []}
                    created_at = None
                    tasks = ()

                return Estado()

            def invoke(self, entrada, config):
                hilos.append(config["configurable"]["thread_id"])
                return {"messages": [AIMessage(content="hola", id="a1")]}

            def update_state(self, cfg, *a, **k):
                hilos.append(cfg["configurable"]["thread_id"])

        return Falso()

    def test_un_turno_del_equipo_sin_permiso_usa_el_hilo_de_clientes(self):
        """El paso pidió el equipo y entretanto sacaron el número de la lista:
        el segundo turno no puede leer la memoria del equipo."""
        from apps.whatsapp.agente.turno import _un_turno

        config = AgentSettings.load()
        config.owner_phones = ""
        config.bookkeeping_phones = ""
        config.save()
        hilos = []
        with patch("apps.whatsapp.agente.turno._build_agent", return_value=self._agente_falso(hilos)):
            turno = _un_turno(self.jaime, "hola", EQUIPO, TurnContext())
        self.assertEqual(set(hilos), {f"wa:{JAIME}"})
        self.assertEqual(turno.rol, CLIENTE_ROL)

    def test_lo_que_se_registra_mira_el_modo_fresco(self):
        """El worker cargó el contacto antes del lock y entretanto su turno lo
        pasó a pedir como cliente."""
        from apps.whatsapp.agente.turno import record_messages

        viejo = WhatsAppContact.objects.get(pk=self.jaime.pk)
        pasar_a_cliente(WhatsAppContact.objects.get(pk=self.jaime.pk))
        hilos = []
        with patch("apps.whatsapp.agente.turno._build_agent", return_value=self._agente_falso(hilos)):
            record_messages(viejo, [("team", "ya le escribí")])
        self.assertEqual(hilos, [f"wa:{JAIME}"])


class ElRolSeDecideUnaVezTests(RolesBase):
    def test_quitar_el_permiso_a_mitad_no_mezcla_agente_e_hilo(self):
        """Agente, tools, prompt e hilo salen del mismo rol decidido: si el
        permiso cae entre una pieza y otra, nada vuelve a preguntar."""
        from apps.whatsapp.agente.roles import RolDecidido

        rol = rol_efectivo(self.jaime)
        self.assertIsInstance(rol, RolDecidido)
        config = AgentSettings.load()
        config.owner_phones = ""
        config.bookkeeping_phones = ""
        config.save()
        self.assertEqual(rol_efectivo(self.jaime, rol), EQUIPO)
        self.assertNotIn("REGLAS DE ORO", build_system_prompt(self.jaime, rol=rol))
        # Las tools del equipo igual se niegan en la llamada (custodiar)
        tools = {t.name: t for t in build_tools(self.jaime, TurnContext(), rol)}
        self.assertNotIn("crear_pedido", tools)
        self.assertEqual(tools["pedir_como_cliente"].invoke({}), NEGADO)

    def test_un_texto_que_dice_equipo_si_se_revisa(self):
        self.assertEqual(rol_efectivo(self.cliente, "equipo"), CLIENTE_ROL)


class ElPasoLlevaLoQueSeHabloTests(RolesBase):
    def test_el_segundo_agente_recibe_lo_ultimo_del_otro_chat(self):
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

        previo = (
            HumanMessage(content="¿qué limonadas hay?", id="h1"),
            AIMessage(content="", tool_calls=[{"name": "buscar_producto", "args": {}, "id": "t"}], id="a0"),
            ToolMessage(content="Limonada de coco...", tool_call_id="t", id="t1"),
            AIMessage(content="Hay de coco a $9.000 y de mango a $8.000", id="a1"),
        )
        textos = []

        def falso(contact, texto, rol, turn_ctx):
            textos.append(texto)
            if rol == EQUIPO:
                turn_ctx.nuevo_rol = CLIENTE_ROL
            return AgentTurn(replies=("ok",), message_ids=(), mutated=False, rol=rol, previous=previo)

        with patch("apps.whatsapp.agente.turno._un_turno", side_effect=falso), patch(
            "apps.whatsapp.agente.turno.sticker_urge", return_value=None
        ):
            run_turn(self.jaime, "mándame dos de la de coco", "pn1", "wamid.1")
        segundo = textos[1]
        self.assertIn("- Quien escribe: ¿qué limonadas hay?", segundo)
        self.assertIn("- Tú: Hay de coco a $9.000", segundo)
        self.assertNotIn("Limonada de coco...", segundo, "lo de las tools no viaja")
        self.assertTrue(segundo.endswith("mándame dos de la de coco"))


class ElVigiaMiraYRespondeEnElMismoHiloTests(RolesBase):
    def test_el_rescate_usa_un_solo_rol_leido_fresco(self):
        from apps.whatsapp.canal import watchdog

        from apps.whatsapp.models import ChatMessage

        ultimo = ChatMessage.objects.create(
            phone=JAIME, direction="inbound", body="mándame un mango", wamid="wamid.r"
        )
        viejo = WhatsAppContact.objects.get(pk=self.jaime.pk)
        # Entre el barrido y el rescate, su turno lo pasó a pedir
        pasar_a_cliente(WhatsAppContact.objects.get(pk=self.jaime.pk))
        mirado, pedido = [], []

        def ultimo_del_cliente(contact, rol=None):
            mirado.append(rol)
            return ""

        def run(contact, texto, **kwargs):
            pedido.append(kwargs.get("rol"))
            return AgentTurn(replies=(), message_ids=(), mutated=False)

        with patch("apps.whatsapp.agente.turno.ultimo_del_cliente", side_effect=ultimo_del_cliente), patch(
            "apps.whatsapp.agente.turno.run_turn", side_effect=run
        ):
            watchdog.rescatar(viejo, ultimo)
        self.assertEqual(mirado, [CLIENTE_ROL])
        self.assertEqual(pedido, [CLIENTE_ROL])


class ElPasoCuentaLoQueYaSeHizoTests(RolesBase):
    def test_un_pedido_creado_junto_con_el_paso_viaja_al_otro_agente(self):
        from langchain_core.messages import ToolMessage

        hecho = (
            ToolMessage(content="Pedido 20261204-ABC123 creado. Total $24.000",
                        name="crear_pedido", tool_call_id="c1", id="t1"),
            ToolMessage(content="Listo: su mensaje pasa al chat del equipo.",
                        name="volver_al_equipo", tool_call_id="c2", id="t2"),
        )
        textos = []

        def falso(contact, texto, rol, turn_ctx):
            textos.append(texto)
            if rol == CLIENTE_ROL:
                turn_ctx.nuevo_rol = EQUIPO
                return AgentTurn(replies=(), message_ids=(), mutated=True, rol=rol, added=hecho)
            return AgentTurn(replies=("ok",), message_ids=(), mutated=False, rol=rol)

        pasar_a_cliente(self.jaime)
        with patch("apps.whatsapp.agente.turno._un_turno", side_effect=falso), patch(
            "apps.whatsapp.agente.turno.sticker_urge", return_value=None
        ):
            run_turn(self.jaime, "confirma el pedido y volvamos", "pn1", "wamid.1")
        self.assertIn("- crear_pedido: Pedido 20261204-ABC123 creado", textos[1])
        self.assertNotIn("- volver_al_equipo", textos[1])

    def test_un_pedido_largo_llega_con_su_total(self):
        from langchain_core.messages import ToolMessage

        detalle = "\n".join(f"- 1x Granizado {i} Grande $12.000" for i in range(12))
        largo = f"Pedido creado.\n{detalle}\nTOTAL $144.000. FALTA la ubicación."
        hecho = (ToolMessage(content=largo, name="crear_pedido", tool_call_id="c1", id="t1"),)
        textos = []

        def falso(contact, texto, rol, turn_ctx):
            textos.append(texto)
            if rol == CLIENTE_ROL:
                turn_ctx.nuevo_rol = EQUIPO
                return AgentTurn(replies=(), message_ids=(), mutated=True, rol=rol, added=hecho)
            return AgentTurn(replies=("ok",), message_ids=(), mutated=False, rol=rol)

        pasar_a_cliente(self.jaime)
        with patch("apps.whatsapp.agente.turno._un_turno", side_effect=falso), patch(
            "apps.whatsapp.agente.turno.sticker_urge", return_value=None
        ):
            run_turn(self.jaime, "confirma y volvamos", "pn1", "wamid.1")
        self.assertIn("TOTAL $144.000. FALTA la ubicación.", textos[1])

    def test_el_sticker_elegido_antes_del_paso_sale(self):
        def falso(contact, texto, rol, turn_ctx):
            if rol == EQUIPO:
                turn_ctx.sticker = "sticker-saludo"
                turn_ctx.nuevo_rol = CLIENTE_ROL
            return AgentTurn(replies=("ok",), message_ids=(), mutated=False, rol=rol)

        with patch("apps.whatsapp.agente.turno._un_turno", side_effect=falso), patch(
            "apps.whatsapp.agente.turno.sticker_urge", return_value=None
        ):
            turno = run_turn(self.jaime, "hola, quiero pedir", "pn1", "wamid.1")
        self.assertEqual(turno.sticker, "sticker-saludo")


class NumeroCompletoTests(TestCase):
    def test_un_numero_de_otro_pais_con_los_mismos_diez_digitos_no_es_el_dueno(self):
        for guardado in ("573164277879", "+57 316 427 7879", "3164277879"):
            config = AgentSettings(owner_phones=guardado)
            with self.subTest(guardado=guardado):
                self.assertTrue(config.is_owner("573164277879"))
                self.assertTrue(config.is_owner("3164277879"))
                self.assertFalse(config.is_owner("13164277879"))
                self.assertFalse(config.is_owner("5213164277879"))
