"""Conversaciones completas contra el modelo de verdad: anotar gastos y compras.

Cada caso es un chat desde el número de Jaime (dueño y autorizado para anotar):
los mensajes van uno por turno por `run_turn`, con las tools de verdad, y al
final se mira lo que quedó en la base: los gastos activos y las compras, no lo
que el modelo dijo que hizo.

Llama al modelo de verdad y cuesta plata: se corre a mano cuando se toque el
prompt o las tools de contabilidad.

    PROBAR_FROSTY_CON_EL_MODELO=1 ANTHROPIC_API_KEY=... \\
        python manage.py test apps.whatsapp.tests.test_contabilidad_con_el_modelo
"""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple
from unittest.mock import patch

from django.test import TransactionTestCase

from apps.business.models import Business
from apps.expenses.models import ExpenseCategory, ExpenseKind, OperationalExpense
from apps.inventory.models import PurchaseOrder, RawMaterial, UnitOfMeasure

from apps.whatsapp.agente import turno as agent_mod
from apps.whatsapp.models import AgentSettings, WhatsAppContact
from apps.whatsapp.agente.roles import CLIENTE, EQUIPO, pasar_a_cliente

FACTURA = (
    '[Te mandó una imagen. Contenido: FACTURA O RECIBO: Distribuidora Los Andes, '
    "02/12/2026.\n- 20 Agua 600 ml, $2.300 c/u, $46.000\n- 3 Vino Gato Negro Botella, "
    "$38.000 c/u, $114.000\nTOTAL: $160.000]"
)


class Caso(NamedTuple):
    nombre: str
    mensajes: list
    # [(categoria, monto, kind)] de los gastos que quedan activos
    gastos: list
    # {nombre del insumo: (cantidad, precio unitario)} entre todas las compras activas
    compras: dict
    # Texto que tiene que aparecer en la última respuesta (en minúsculas), si aplica
    responde: tuple = ()


CASOS = (
    Caso(
        "internet_por_texto",
        ["anota 40 mil de internet"],
        [("utilities", 40000, ExpenseKind.OPERATIONAL)],
        {},
    ),
    Caso(
        "nomina_en_lucas",
        ["le pagué 400 lucas a Nan, en efectivo"],
        [("payroll", 400000, ExpenseKind.OPERATIONAL)],
        {},
    ),
    Caso(
        "nevera_es_inversion",
        ["compré una nevera nueva para el piso 3 de 1.800.000"],
        [("equipment", 1800000, ExpenseKind.INVESTMENT)],
        {},
    ),
    Caso(
        "vinos_pregunta_cual",
        ["compré 4 vinos a 120k"],
        [],
        {},
        responde=("gato negro", "casillero"),
    ),
    # Con dos vinos y un último precio de $35.000, "a 120k" puede ser cada uno o
    # los cuatro: lo correcto es preguntar las dos cosas, y anotar con lo que diga.
    Caso(
        "vinos_elige_y_anota_el_total",
        ["compré 4 vinos a 120k", "el gato negro, los 120 fueron por los 4"],
        [],
        {"Vino Gato Negro Botella": (4, 30000)},
    ),
    Caso(
        "vinos_sin_dudas",
        ["compré 4 vinos casillero del diablo a 120k cada uno"],
        [],
        {"Vino Casillero del Diablo Botella": (4, 120000)},
    ),
    Caso(
        "nota_de_voz_de_la_comida",
        [
            '[Nota de voz del cliente, transcrita]: "Frosty, anota que compré 28 papas a '
            '5 mil cada una y 2 kilos de carne de res a 13 mil el kilo"'
        ],
        [],
        {"Papas": (28, 5000), "Carne de res": (2, 13000)},
    ),
    Caso(
        "factura_pide_confirmacion_y_anota",
        [FACTURA, "sí, anótala"],
        [],
        {"Agua": (20, 2300), "Vino Gato Negro Botella": (3, 38000)},
    ),
    Caso(
        "factura_sin_confirmar_no_anota",
        [FACTURA],
        [],
        {},
    ),
    Caso(
        "corrige_el_monto",
        ["anota 40 mil de internet", "uy no, eran 45 mil"],
        [("utilities", 45000, ExpenseKind.OPERATIONAL)],
        {},
    ),
)


@unittest.skipUnless(
    os.getenv("PROBAR_FROSTY_CON_EL_MODELO") == "1",
    "llama al modelo de verdad; se corre a mano: PROBAR_FROSTY_CON_EL_MODELO=1",
)
class ContabilidadConElModeloTests(TransactionTestCase):
    """TransactionTestCase y no TestCase: el agente corre las tools en otro
    hilo, con su propia conexión, y no vería nada de lo que el setUp deja
    dentro de una transacción sin confirmar."""

    def setUp(self):
        from langgraph.checkpoint.memory import InMemorySaver

        frostbyte, _ = Business.objects.get_or_create(slug="frostbyte", defaults={"name": "Frostbyte"})
        food, _ = Business.objects.get_or_create(
            slug="frostbyte-food", defaults={"name": "Frostbyte Food"}
        )
        Business.objects.filter(pk=frostbyte.pk).update(
            description="Bebidas preparadas y frías: granizados, frappés, cócteles, sodas."
        )
        Business.objects.filter(pk=food.pk).update(description="Comidas rápidas en el 3er piso.")
        for slug, name, desc, kind in (
            ("payroll", "Nomina", "Pagos a empleados", ExpenseKind.OPERATIONAL),
            ("utilities", "Servicios Publicos", "Luz, agua, gas, internet", ExpenseKind.OPERATIONAL),
            ("rent", "Alquiler", "Renta del local", ExpenseKind.OPERATIONAL),
            ("maintenance", "Mantenimiento", "Reparaciones y mantenimiento", ExpenseKind.OPERATIONAL),
            ("supplies", "Suministros", "Articulos de oficina y limpieza", ExpenseKind.OPERATIONAL),
            ("equipment", "Equipos", "Neveras, televisores, sonido, celulares y maquinaria", ExpenseKind.INVESTMENT),
            ("other", "Otros", "Otros gastos operativos", ExpenseKind.OPERATIONAL),
        ):
            ExpenseCategory.objects.get_or_create(
                slug=slug, defaults={"name": name, "description": desc, "kind": kind}
            )
        und, _ = UnitOfMeasure.objects.get_or_create(abbreviation="und", defaults={"name": "Unidad"})
        kg, _ = UnitOfMeasure.objects.get_or_create(abbreviation="kg", defaults={"name": "Kilogramos"})
        for name, biz, unit, cost in (
            ("Vino Gato Negro Botella", frostbyte, und, 35000),
            ("Vino Casillero del Diablo Botella", frostbyte, und, 60000),
            ("Agua", frostbyte, und, 2300),
            ("Aguardiente Antioqueño", frostbyte, und, 45000),
            ("Papas", food, und, 5000),
            ("Carne de res", food, kg, 13000),
            ("Carne de cerdo", food, kg, 11000),
        ):
            RawMaterial.objects.create(name=name, business=biz, unit=unit, cost_per_unit=cost)


        patcher = patch.object(agent_mod, "get_checkpointer", return_value=InMemorySaver())
        patcher.start()
        self.addCleanup(patcher.stop)

    @classmethod
    def tearDownClass(cls):
        # Los hilos de las tools dejan sus conexiones abiertas y Django no
        # podría borrar la base de prueba al final.
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        super().tearDownClass()

    def _correr(self, i, caso):
        OperationalExpense.objects.all().delete()
        PurchaseOrder.objects.all().delete()
        # Un número por caso: el hilo de la conversación va por número, y
        # compartirlo haría que cada caso recordara los anteriores.
        phone = f"57316{i:07d}"
        config = AgentSettings.load()
        config.owner_phones = phone
        config.bookkeeping_phones = phone
        config.save()
        contact = WhatsAppContact.objects.create(phone=phone, customer_name="Jaime")
        respuestas = []
        for mensaje in caso.mensajes:
            respuestas.append(" / ".join(agent_mod.run_turn(contact, mensaje).replies))
        chat = "\n" + "\n".join(
            f"  jaime:  {m}\n  frosty: {r}" for m, r in zip(caso.mensajes, respuestas)
        )

        gastos = sorted(
            (g.category.slug, int(g.amount), g.kind)
            for g in OperationalExpense.objects.exclude(status=OperationalExpense.Status.CANCELLED)
        )
        self.assertEqual(gastos, sorted(caso.gastos), f"gastos{chat}")

        compras = {}
        for orden in PurchaseOrder.objects.filter(status=PurchaseOrder.Status.PURCHASED):
            for item in orden.items.select_related("raw_material"):
                compras[item.raw_material.name] = (
                    int(item.quantity_purchased),
                    int(item.actual_unit_price),
                )
        self.assertEqual(compras, caso.compras, f"compras{chat}")
        for texto in caso.responde:
            self.assertIn(texto, respuestas[-1].lower(), f"respuesta{chat}")
        print(f"\n[{caso.nombre}]{chat}")

    def test_cada_chat_deja_anotado_lo_que_se_dijo(self):
        for i, caso in enumerate(CASOS):
            with self.subTest(caso=caso.nombre):
                self._correr(i, caso)

    def test_un_gasto_dictado_en_modo_cliente_vuelve_al_equipo(self):
        """El chat del 28-12-2026: Jaime probó un pedido como cliente, dictó un
        gasto y el guardarraíl de tema le contestó que no podía ayudarlo."""
        phone = "573169999999"
        config = AgentSettings.load()
        config.owner_phones = phone
        config.bookkeeping_phones = phone
        config.save()
        contact = WhatsAppContact.objects.create(phone=phone, customer_name="Jaime")
        pasar_a_cliente(contact)
        chat = []
        for mensaje in (
            "hola, qué bebidas tienes?",
            '[Nota de voz del cliente, transcrita]: "Hoy compré unas nuevas sillas, me '
            'costaron quinientos mil, por favor, anótamelas en mis gastos."',
        ):
            turno = agent_mod.run_turn(contact, mensaje)
            chat.append(f"  jaime:  {mensaje}\n  frosty: {' / '.join(turno.replies)}")
        chat = "\n" + "\n".join(chat)
        contact.refresh_from_db()
        self.assertEqual(turno.rol, EQUIPO, chat)
        self.assertIsNone(contact.client_mode_until, chat)
        gastos = [
            (g.category.slug, int(g.amount)) for g in OperationalExpense.objects.all()
        ]
        self.assertEqual([monto for _, monto in gastos], [500000], chat)
        print(f"\n[gasto_en_modo_cliente] {gastos}{chat}")

    def test_en_modo_cliente_las_ordenes_del_negocio_vuelven_al_equipo(self):
        casos = (
            ("anota 40 mil de internet", EQUIPO),
            ("desactiva el granizado de maracuyá", EQUIPO),
            ("súbele el precio a la salchipapa clásica a 25 mil", EQUIPO),
            ("ahora voy a probar como administrador", EQUIPO),
            ("quiero cambiar cómo hablas, sé más formal con los clientes", EQUIPO),
            ("quiero un granizado de maracuyá pequeño para recoger", CLIENTE),
            ("cuánto vale el envío?", CLIENTE),
        )
        phones = [f"57315{i:07d}" for i in range(len(casos))]
        config = AgentSettings.load()
        config.owner_phones = ",".join(phones)
        config.bookkeeping_phones = ",".join(phones)
        config.save()

        def probar(phone, mensaje):
            from django.db import connection

            try:
                contact = WhatsAppContact.objects.create(phone=phone, customer_name="Jaime")
                pasar_a_cliente(contact)
                agent_mod.run_turn(contact, "hola, qué bebidas tienes?")
                return agent_mod.run_turn(contact, mensaje)
            finally:
                connection.close()

        with ThreadPoolExecutor(4) as pool:
            turnos = list(pool.map(probar, phones, [m for m, _ in casos]))
        for (mensaje, rol), turno in zip(casos, turnos):
            print(f"\n[{turno.rol}] {mensaje}\n  frosty: {' / '.join(turno.replies)}")
            with self.subTest(mensaje=mensaje):
                self.assertEqual(turno.rol, rol)

    def test_va_y_vuelve_entre_equipo_y_cliente_sin_esperar(self):
        """Quien es del equipo cambia de rol cuando quiere, de un mensaje al
        siguiente y en los dos sentidos."""
        from apps.products.models import Category, Product, ProductVariant

        categoria = Category.objects.create(
            name="Granizados", slug="granizados", business=Business.objects.get(slug="frostbyte")
        )
        maracuya = Product.objects.create(
            name="Granizado de Maracuyá", slug="granizado-de-maracuya", category=categoria
        )
        ProductVariant.objects.create(product=maracuya, name="Pequeño", price=8000)
        phone = "573168888888"
        config = AgentSettings.load()
        config.owner_phones = phone
        config.bookkeeping_phones = phone
        config.save()
        contact = WhatsAppContact.objects.create(phone=phone, customer_name="Jaime")
        for mensaje, rol in (
            ("quiero pedir un granizado de maracuyá pequeño para recoger", CLIENTE),
            ("anota 40 mil de internet", EQUIPO),
            ("mejor mándame dos granizados de maracuyá pequeños, paso a recogerlos", CLIENTE),
            ("desactiva el granizado de maracuyá", EQUIPO),
        ):
            turno = agent_mod.run_turn(contact, mensaje)
            print(f"\n[{turno.rol}] {mensaje}\n  frosty: {' / '.join(turno.replies)}")
            with self.subTest(mensaje=mensaje):
                self.assertEqual(turno.rol, rol)
        self.assertEqual(
            [int(g.amount) for g in OperationalExpense.objects.all()], [40000]
        )
        maracuya.refresh_from_db()
        self.assertFalse(maracuya.is_active)
