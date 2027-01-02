"""Cada pregunta del dueño tiene de dónde contestarse (ver preguntas.py).

Sin modelo: se corre la consulta con las tools del área que atiende y se mira
que el dato salga. Lo que decide el modelo está en test_preguntas_con_el_modelo.
"""

from django.test import TestCase

from apps.orders.models import Order
from apps.products.models import Product
from apps.search import normalize_text
from apps.whatsapp.agente.clientes.tools import TurnContext, build_tools
from apps.whatsapp.agente.equipo import areas, datos
from apps.whatsapp.agente.roles import CLIENTE, EQUIPO, NEGADO
from apps.whatsapp.models import AgentSettings, WhatsAppContact
from apps.whatsapp.tests.preguntas import dia, preguntas, sembrar

JAIME = "573164277879"
CONTADORA = "573001112233"


class PreguntasBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        sembrar()
        config = AgentSettings.load()
        config.owner_phones = JAIME
        config.bookkeeping_phones = f"{JAIME},{CONTADORA}"
        config.save()
        cls.jaime = WhatsAppContact.objects.create(phone=JAIME, customer_name="Jaime")

    def setUp(self):
        self.turn = TurnContext("1", "wamid.1")

    def tools(self, area):
        disponibles = {t.name: t for t in build_tools(self.jaime, self.turn, EQUIPO)}
        una = next(a for a in areas.AREAS if a.nombre == area)
        return {t.name: t for t in areas.tools_del_area(una, self.jaime, self.turn, disponibles)}

    def datos(self, **args):
        return self.tools("ventas")["consultar_datos"].invoke(args)


class PreguntasTests(PreguntasBase):
    def test_cada_pregunta_tiene_de_donde_contestarse(self):
        for p in preguntas():
            with self.subTest(pregunta=p.texto):
                salida = self.tools(p.area)[p.tool].invoke(p.args)
                plano = normalize_text(salida)
                for dato in p.dice:
                    self.assertIn(normalize_text(dato), plano, salida[:1500])
                for dato in p.no_dice:
                    self.assertNotIn(normalize_text(dato), plano, salida[:1500])

    def test_los_granizados_con_alcohol_salen_completos(self):
        """Lo que Frosty no supo contestar el 1 de enero de 2027: buscar por
        nombre devolvía "Granizados: 5 de 6 activos" y ningún producto."""
        carta = self.tools("carta")["ver_carta"].invoke({"categoria": "granizados"})
        self.assertIn("con alcohol, intenso", carta)
        self.assertIn("con aguardiente", carta)
        self.assertRegex(carta, r"Atardecer.*lleva:.*Vodka")
        self.assertIn("ver_carta", self.tools("carta")["buscar_en_carta"].invoke({"texto": "alcohol"}))

    def test_a_un_cliente_tambien_le_salen_los_que_dicen_el_licor(self):
        buscar = next(
            t for t in build_tools(self.jaime, self.turn, CLIENTE) if t.name == "buscar_producto"
        )
        salida = buscar.invoke({"texto": "granizados con alcohol"})
        self.assertIn("con alcohol, intenso", salida)
        self.assertIn("con aguardiente", salida)
        self.assertLess(salida.index("Volcán"), salida.index("Mango Biche"))

    def test_una_categoria_que_no_existe_dice_cuales_hay(self):
        salida = self.tools("carta")["ver_carta"].invoke({"categoria": "xyzw"})
        self.assertIn("Granizados", salida)


class DatosTests(PreguntasBase):
    def test_lo_privado_no_se_abre(self):
        for args in (
            {"tabla": "personal", "mostrar": ["password"]},
            {"tabla": "personal", "filtros": {"password__startswith": "a"}},
            {"tabla": "turnos", "filtros": {"user__password__contains": "a"}},
            {"tabla": "turnos", "agrupar": ["user__email"]},
            {"tabla": "turnos", "ordenar": ["user__password"]},
            {"tabla": "turnos", "medidas": ["max:user__password"]},
            {"tabla": "pedidos", "mostrar": ["access_code"]},
            {"tabla": "pedidos", "mostrar": ["user__username"]},
            {"tabla": "whatsapp.AgentSettings"},
            {"tabla": "pedidos", "filtros": {"total__regex": "1"}},
        ):
            with self.subTest(args=args):
                self.assertIn("no sirve", self.datos(**args))

    def test_todo_lo_escrito_en_tablas_existe(self):
        for tabla in datos.TABLAS:
            with self.subTest(tabla=tabla):
                self.assertNotIn("no sirve", self.datos(tabla=tabla))
        self.assertIn("order->pedidos", datos.build_prompt())

    def test_no_infla_una_suma_al_cruzar_el_detalle(self):
        salida = self.datos(
            tabla="pedidos", medidas=["sum:total"], filtros={"items__quantity__gte": 1}
        )
        self.assertIn("varias veces", salida)

    def test_hasta_un_dia_incluye_ese_dia(self):
        filtros = {"created_at__gte": dia(1), "created_at__lte": dia(1)}
        self.assertIn('"count":2', self.datos(tabla="pedidos", filtros=filtros, medidas=["count"]))
        rango = {"created_at__range": [dia(1), dia(0)]}
        self.assertIn('"count":4', self.datos(tabla="pedidos", filtros=rango, medidas=["count"]))

    def test_dice_cuando_hay_mas_de_lo_que_mostro(self):
        salida = self.datos(tabla="pedidos", mostrar=["customer_name"], limite=2)
        self.assertIn("2 de 6 filas. Hay más", salida)

    def test_una_consulta_mal_armada_no_tumba_el_turno(self):
        for args in (
            {"tabla": "nada"},
            {"tabla": "pedidos", "filtros": {"created_at__gte": "ayer"}},
            {"tabla": "pedidos", "filtros": {"total": "mucho"}},
            {"tabla": "pedidos", "medidas": ["promedio:total"]},
            {"tabla": "pedidos", "medidas": ["sum:customer_name"]},
            {"tabla": "pedidos", "agrupar": ["status"], "ordenar": ["total"]},
        ):
            with self.subTest(args=args):
                salida = self.datos(**args)
                self.assertTrue("no sirve" in salida or "no pudo" in salida, salida)
        self.assertEqual(Order.objects.count(), 6)

    def test_leer_lo_que_escribio_un_cliente_queda_marcado(self):
        self.datos(tabla="productos", mostrar=["name"])
        self.assertFalse(self.turn.leyo_terceros)
        self.datos(tabla="mensajes_whatsapp", mostrar=["body"])
        self.assertTrue(self.turn.leyo_terceros)

    def test_solo_el_dueno(self):
        contadora = WhatsAppContact.objects.create(phone=CONTADORA)
        nombres = {t.name for t in build_tools(contadora, self.turn, EQUIPO)}
        self.assertFalse(nombres & {"consultar_datos", "ver_carta"})
        tool = self.tools("ventas")["consultar_datos"]
        config = AgentSettings.load()
        config.owner_phones = ""
        config.save()
        self.assertEqual(tool.invoke({"tabla": "pedidos"}), NEGADO)

    def test_no_cambia_nada(self):
        antes = list(Product.objects.values_list("pk", "updated_at"))
        self.datos(tabla="productos")
        self.assertEqual(list(Product.objects.values_list("pk", "updated_at")), antes)
