"""Quién escribe y qué puede tocar (roles.py).

Invariantes de seguridad: un cliente nunca tiene en las manos una tool del
equipo, y si por un error futuro la tuviera, la tool se niega sola.
"""

from django.test import TestCase

from apps.business.models import Business
from apps.expenses.models import ExpenseCategory, OperationalExpense
from apps.products.models import Category, Product, ProductVariant

from .models import AgentSettings, WhatsAppContact
from .roles import NEGADO
from .tools import TurnContext, build_tools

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

    def _nombres(self, contact, turn=None):
        return {t.name for t in build_tools(contact, turn)}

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
