"""El puente al panel (panel.py): qué abre, qué frena y qué registra."""

from datetime import timedelta
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.business.models import Business
from apps.expenses.models import ExpenseCategory, OperationalExpense
from apps.orders.models import StoreSettings
from apps.inventory.models import RawMaterial, UnitOfMeasure
from apps.products.models import Category, Product

from apps.whatsapp.agente.equipo import panel as adm
from apps.whatsapp.agente.turno import MUTATING_TOOLS, build_system_prompt
from apps.whatsapp.models import AgentSettings, PanelAction, WhatsAppContact
from apps.whatsapp.agente.roles import EQUIPO, NEGADO
from apps.whatsapp.agente.clientes.tools import TurnContext, build_tools

JAIME = "573164277879"
SOCIA = "573182371257"
CONTADORA = "573001112233"
CLIENTE = "573009998877"


class OperacionesTests(SimpleTestCase):
    def test_lo_del_dia_a_dia_esta_abierto(self):
        ops = adm.operaciones()
        for clave in (
            ("PATCH", "orders/store-settings/"),
            ("GET", "analytics/financial/summary/"),
            ("GET", "orders/product_stats/"),
            ("PATCH", "products/{slug}/"),
            ("POST", "inventory/raw-materials/{pk}/adjust_stock/"),
            ("POST", "inventory/purchase-orders/{pk}/items/{item_id}/purchase/"),
            ("POST", "orders/{pk}/mark_paid/"),
        ):
            self.assertIn(clave, ops)

    def test_cuentas_y_sesiones_no_se_abren(self):
        for (_, ruta) in adm.operaciones():
            self.assertFalse(
                ruta.startswith(("auth/", "users/", "push/", "spotify/", "whatsapp/webhook", "whatsapp/agent")), ruta
            )
        for metodo, ruta in (
            ("GET", "users/"), ("POST", "users/1/reset_password/"), ("PATCH", "auth/me/"),
            ("POST", "auth/change-password/"), ("GET", "../admin/"), ("GET", "products/../users/"),
            ("GET", "//users/"), ("GET", "products/?x=/users/"),
            ("PATCH", "whatsapp/agent-settings/"),
        ):
            with self.subTest(ruta=ruta):
                self.assertIsNone(adm._buscar_operacion(metodo, ruta)[0])

    def test_toda_operacion_se_puede_describir(self):
        for op in adm.operaciones().values():
            with self.subTest(op=op[:2]):
                self.assertIn(op.ruta, adm.describir(op))

    def test_las_descripciones_traen_campos_y_filtros(self):
        ops = adm.operaciones()
        crear = adm.describir(ops[("POST", "orders/")])
        self.assertIn("product_variant_id*", crear)
        self.assertIn("date: custom|today", adm.describir(ops[("GET", "orders/stats/")]))
        # Al editar, nada es obligatorio
        self.assertNotIn("*", adm.describir(ops[("PATCH", "products/{slug}/")]))
        # De un producto, por aquí solo se abre mover de categoría y poco más
        self.assertNotIn("is_active", adm.describir(ops[("PATCH", "products/{slug}/")]))

    def test_recortar_una_lista_avisa_que_falta(self):
        lista = [{"id": i, "nota": "x" * 200} for i in range(100)]
        texto = adm._para_el_modelo({"count": 300, "results": lista})
        self.assertIn("de 300. Faltan", texto)
        self.assertLess(len(texto), adm.LARGO_RESPUESTA + 300)
        self.assertIn("[100 de 100]", adm._para_el_modelo(lista, campos=["id"]))


class PanelBase(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("principal", password="x", role="admin")
        self.nancy = User.objects.create_user(
            "nan", password="x", role="admin", phone="3182371257"
        )
        config = AgentSettings.load()
        config.owner_phones = f"{JAIME},{SOCIA}"
        config.bookkeeping_phones = f"{JAIME},{CONTADORA}"
        config.save()
        self.jaime = WhatsAppContact.objects.create(phone=JAIME, customer_name="Jaime")
        frostbyte, _ = Business.objects.get_or_create(
            slug="frostbyte", defaults={"name": "Frostbyte"}
        )
        self.categoria = Category.objects.create(name="Raspados", business=frostbyte)

    def tools(self, contact=None, mensaje="wamid.1"):
        turn = TurnContext(phone_number_id="1", message_id=mensaje)
        return {t.name: t for t in build_tools(contact or self.jaime, turn, EQUIPO)}

    def hacer(self, metodo, ruta, datos=None, tools=None, **extra):
        return (tools or self.tools())["panel_hacer"].invoke(
            {"metodo": metodo, "ruta": ruta, "datos": datos or {}, "resumen": "algo", **extra}
        )


class QuienTests(PanelBase):
    PANEL = {"panel_consultar", "panel_hacer", "panel_confirmar"}

    def test_solo_el_dueno_tiene_el_panel(self):
        self.assertTrue(self.PANEL <= set(self.tools()))
        for phone in (CONTADORA, CLIENTE):
            contact = WhatsAppContact.objects.create(phone=phone)
            self.assertFalse(self.PANEL & set(self.tools(contact)), phone)

    def test_si_lo_sacan_de_la_lista_a_mitad_del_turno_se_niega(self):
        tools = self.tools()
        AgentSettings.objects.update(owner_phones=SOCIA)
        self.assertEqual(
            self.hacer("PATCH", "orders/store-settings/", {"is_open": True}, tools), NEGADO
        )
        self.assertFalse(PanelAction.objects.exists())

    def test_actua_con_la_cuenta_de_quien_escribe(self):
        socia = WhatsAppContact.objects.create(phone=SOCIA)
        self.assertEqual(adm.cuenta_admin(socia), self.nancy)
        self.assertEqual(adm.cuenta_admin(self.jaime), self.admin)

    def test_un_empleado_o_una_cuenta_apagada_no_sirven(self):
        User.objects.all().update(is_active=False)
        User.objects.create_user("mesero", password="x", role="employee", phone="3164277879")
        self.assertIsNone(adm.cuenta_admin(self.jaime))
        self.assertIn("NO se hizo (403)", self.hacer("PATCH", "orders/store-settings/", {}))

    def test_el_prompt_y_las_tools_que_escriben(self):
        self.assertIn("EL PANEL:", build_system_prompt(self.jaime, rol=EQUIPO))
        self.assertTrue(adm.MUTATING <= MUTATING_TOOLS)


class HacerTests(PanelBase):
    def test_prende_los_domicilios_y_queda_en_la_bitacora(self):
        StoreSettings.objects.update_or_create(pk=1, defaults={"customer_ordering_enabled": False})
        r = self.hacer("PATCH", "orders/store-settings/", {"customer_ordering_enabled": True})
        self.assertIn("HECHO", r)
        self.assertIn("customer_ordering_enabled: false -> true", r)
        self.assertTrue(StoreSettings.load().customer_ordering_enabled)
        accion = PanelAction.objects.get()
        self.assertEqual(accion.status, PanelAction.Status.DONE)
        self.assertFalse(accion.before["customer_ordering_enabled"])

    def test_consulta_y_renombra_una_categoria(self):
        tools = self.tools()
        r = tools["panel_consultar"].invoke(
            {"ruta": "categories/", "parametros": {"search": "raspados"}, "campos": ["slug"]}
        )
        self.assertIn(self.categoria.slug, r)
        r = self.hacer(
            "PATCH", f"categories/{self.categoria.slug}/", {"description": "Con hielo"}, tools
        )
        self.assertIn("HECHO", r)
        self.categoria.refresh_from_db()
        self.assertEqual(self.categoria.description, "Con hielo")

    def test_lo_que_la_api_rechaza_se_cuenta_como_no_hecho(self):
        r = self.hacer("POST", "inventory/raw-materials/", {})
        self.assertIn("NO se hizo (400)", r)
        self.assertEqual(PanelAction.objects.get().status, PanelAction.Status.FAILED)

    def test_si_la_vista_revienta_no_lo_da_por_hecho(self):
        with patch.object(adm, "llamar", side_effect=RuntimeError("boom")):
            r = self.hacer("POST", "inventory/raw-materials/", {"name": "X"})
        self.assertIn("no se sabe", r)
        self.assertEqual(PanelAction.objects.get().status, PanelAction.Status.FAILED)

    def test_de_un_producto_solo_se_abre_lo_que_no_tiene_tool(self):
        producto = Product.objects.create(name="Lulo", description="x", category=self.categoria)
        otra = Category.objects.create(name="Malteadas", business=self.categoria.business)
        ruta = f"products/{producto.slug}/"
        self.assertIn("NO se hizo", self.hacer("PATCH", ruta, {"is_active": False}))
        self.assertIn("HECHO", self.hacer("PATCH", ruta, {"category": otra.pk}))
        producto.refresh_from_db()
        self.assertTrue(producto.is_active)
        self.assertEqual(producto.category, otra)


class RepetidoTests(PanelBase):
    def test_el_reintento_del_mismo_mensaje_no_suma_dos_veces(self):
        unidad = UnitOfMeasure.objects.create(name="botellas", abbreviation="bot")
        ron = RawMaterial.objects.create(
            name="Ron", business=self.categoria.business, unit=unidad, current_stock=0, cost_per_unit=1
        )
        ruta, datos = f"inventory/raw-materials/{ron.pk}/adjust_stock/", {"adjustment": 5}
        self.assertIn("HECHO", self.hacer("POST", ruta, datos, self.tools(mensaje="w1")))
        self.assertIn("YA se hizo", self.hacer("POST", ruta, datos, self.tools(mensaje="w1")))
        como_texto = {"adjustment": "5.0"}
        self.assertIn("YA se hizo", self.hacer("POST", ruta, como_texto, self.tools(mensaje="w1")))
        ron.refresh_from_db()
        self.assertEqual(ron.current_stock, 5)
        # Si se cortó mientras corría no se da por hecho: se mira y se puede repetir
        PanelAction.objects.update(status=PanelAction.Status.RUNNING)
        self.assertIn("no se sabe", self.hacer("POST", ruta, datos, self.tools(mensaje="w1")))
        ron.refresh_from_db()
        self.assertEqual(ron.current_stock, 5)
        # En otro mensaje sí: son otras cinco
        self.assertIn("HECHO", self.hacer("POST", ruta, datos, self.tools(mensaje="w2")))
        ron.refresh_from_db()
        self.assertEqual(ron.current_stock, 10)


    def test_el_reintento_ve_lo_hecho_antes_de_agregar_algo_parecido(self):
        ruta = "inventory/raw-materials/"
        with patch.object(adm, "llamar", return_value=(201, {"id": 1})) as llamar:
            self.hacer("POST", ruta, {"name": "Ron"}, self.tools(mensaje="w1"))
            # Dos cosas distintas en el mismo intento van seguidas
            seguido = self.tools(mensaje="w2")
            self.assertIn("HECHO", self.hacer("POST", ruta, {"name": "Ron"}, seguido))
            self.assertIn("HECHO", self.hacer("POST", ruta, {"name": "Vodka"}, seguido))
            self.assertEqual(llamar.call_count, 3)
            # Al reintentar, lo mismo escrito de otra forma no pasa de una
            reintento = self.tools(mensaje="w1")
            r = self.hacer("POST", ruta, {"name": "Ron", "supplier": ""}, reintento)
            self.assertIn("ya se había pedido", r)
            self.assertIn("Ron", r)
            self.assertEqual(llamar.call_count, 3)
            # Tampoco inventando el código: hay que haber leído el aviso
            r = self.hacer("POST", ruta, {"name": "Tequila"}, reintento, visto=999999999)
            self.assertIn("ya se había pedido", r)
            self.assertEqual(llamar.call_count, 3)
            # Lo que se interrumpió no se cuenta como hecho, aunque sea idéntico
            previa = PanelAction.objects.filter(turn_id="w1")
            previa.update(status=PanelAction.Status.RUNNING)
            for _ in range(2):
                r = self.hacer("POST", ruta, {"name": "Ron"}, reintento)
                self.assertIn("no se sabe", r)
            self.assertEqual(llamar.call_count, 3)
            visto = previa.get().pk
            r = self.hacer("POST", ruta, {"name": "Tequila"}, reintento, visto=visto)
            self.assertIn("HECHO", r)

    def test_no_decir_la_cantidad_es_pedir_una(self):
        self.assertEqual(
            adm._igual({"product_variant_id": 3}),
            adm._igual({"product_variant_id": "3", "quantity": 1}),
        )
        self.assertNotEqual(adm._igual({"quantity": 2}), adm._igual({}))

    def test_dos_iguales_a_la_vez_se_hacen_una_vez(self):
        turn = TurnContext("1", "w1")
        tools = {t.name: t for t in adm.build_admin_tools(self.jaime, turn, "cuentas")}
        ocupado = []
        with patch.object(
            adm, "_ejecutar", side_effect=lambda *a: ocupado.append(turn.candado.locked()) or "HECHO"
        ):
            self.hacer("POST", "inventory/raw-materials/", {"name": "X"}, tools)
        self.assertEqual(ocupado, [True])


class ConfirmarTests(PanelBase):
    def setUp(self):
        super().setUp()
        categoria, _ = ExpenseCategory.objects.get_or_create(
            slug="utilities", defaults={"name": "Servicios"}
        )
        self.gasto = OperationalExpense.objects.create(
            category=categoria, description="Luz", amount=50000, expense_date=timezone.localdate(),
            business=Business.objects.get(slug="frostbyte"),
        )
        self.ruta = f"expenses/{self.gasto.pk}/"
        self.leer = patch.object(adm.intencion, "leer_confirmacion", return_value="si").start()
        self.addCleanup(patch.stopall)

    def existe(self):
        return OperationalExpense.objects.filter(pk=self.gasto.pk).exists()

    def proponer(self, **kw):
        self.assertIn("PENDIENTE", self.hacer("DELETE", self.ruta, **kw))
        return PanelAction.objects.latest("pk")

    def confirmar(self, accion, mensaje="wamid.2", contact=None):
        return self.tools(contact, mensaje)["panel_confirmar"].invoke({"codigo": accion.pk})

    def test_borrar_espera_el_si_en_otro_mensaje(self):
        tools = self.tools()
        accion = self.proponer(tools=tools)
        self.assertTrue(self.existe())
        # El modelo no se puede confirmar solo dentro del mismo mensaje
        self.assertIn("Todavía no", tools["panel_confirmar"].invoke({"codigo": accion.pk}))
        self.assertTrue(self.existe())
        self.assertIn("HECHO", self.confirmar(accion))
        self.assertFalse(self.existe())
        accion.refresh_from_db()
        self.assertEqual(accion.before["description"], "Luz")
        # Y una sola vez
        self.assertIn("ya no está pendiente", self.confirmar(accion, "wamid.3"))

    def test_si_no_dijo_que_si_no_se_hace_aunque_el_modelo_confirme(self):
        accion = self.proponer()
        self.leer.return_value = "dudoso"
        self.assertIn("NO se hizo", self.confirmar(accion))
        self.leer.return_value = "no"
        self.assertIn("NO se hizo", self.confirmar(accion))
        self.assertTrue(self.existe())
        # Un "no" la descarta: un "sí" posterior a otra cosa no la revive
        self.leer.return_value = "si"
        self.assertIn("ya no está pendiente", self.confirmar(accion))
        self.assertTrue(self.existe())

    def test_un_area_no_confirma_lo_de_otra(self):
        accion = self.proponer()
        tools = {
            t.name: t for t in adm.build_admin_tools(self.jaime, TurnContext("1", "w9"), "local")
        }
        self.assertIn("otra área", tools["panel_confirmar"].invoke({"codigo": accion.pk}))
        self.assertTrue(self.existe())

    def test_vence_y_es_de_quien_lo_propuso(self):
        accion = self.proponer()
        socia = WhatsAppContact.objects.create(phone=SOCIA)
        self.assertIn("No hay nada", self.confirmar(accion, contact=socia))
        PanelAction.objects.update(created_at=timezone.now() - timedelta(hours=1))
        self.assertIn("venció", self.confirmar(accion))
        self.assertTrue(self.existe())

    def test_anular_por_el_estado_tambien_pide_confirmar(self):
        for metodo, ruta, datos in (
            ("PATCH", self.ruta, {"status": "cancelled"}),
            ("POST", "orders/1/update_status/", {"status": "cancelled"}),
        ):
            with self.subTest(ruta=ruta, metodo=metodo):
                self.assertIn("PENDIENTE", self.hacer(metodo, ruta, datos))

    def test_tras_leer_un_chat_todo_cambio_pide_confirmar(self):
        tools = self.tools()
        datos = {"customer_ordering_enabled": True}
        tools["panel_consultar"].invoke({"ruta": "whatsapp/conversations/"})
        self.assertIn("PENDIENTE", self.hacer("PATCH", "orders/store-settings/", datos, tools))
