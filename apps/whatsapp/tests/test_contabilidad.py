"""Pruebas de los gastos y compras anotados por WhatsApp (contabilidad.py).

Lo que no se puede romper: que solo los números autorizados vean las tools y
el prompt, que el gasto salga pagado y con su categoría (si no, /gastos y las
cuentas del mes no lo ven), que la compra suba el stock como en el panel, que
el modelo nunca tenga que sumar, y que anular devuelva todo a como estaba.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import Business
from apps.expenses.models import ExpenseCategory, ExpenseKind, OperationalExpense
from apps.inventory.models import PurchaseOrder, RawMaterial, UnitOfMeasure

from apps.whatsapp.agente.turno import MUTATING_TOOLS, build_system_prompt
from apps.whatsapp.agente.equipo.contabilidad import MUTATING, pesos
from apps.whatsapp.models import AgentSettings, BookkeepingEntry, WhatsAppContact
from apps.whatsapp.agente.clientes.tools import TurnContext, build_tools

JAIME = "573164277879"
EMPLEADA = "573001112233"
CLIENTE = "573009998877"

PROPIAS = {"anotar_gasto", "buscar_insumo", "anotar_compra", "ultimos_anotados", "anular_anotado"}


class ContabilidadBase(TestCase):
    def setUp(self):
        self.frostbyte, _ = Business.objects.get_or_create(
            slug="frostbyte", defaults={"name": "Frostbyte"}
        )
        self.food, _ = Business.objects.get_or_create(
            slug="frostbyte-food", defaults={"name": "Frostbyte Food"}
        )
        self.nomina, _ = ExpenseCategory.objects.get_or_create(
            slug="payroll", defaults={"name": "Nomina", "description": "Pagos a empleados"}
        )
        self.servicios, _ = ExpenseCategory.objects.get_or_create(
            slug="utilities", defaults={"name": "Servicios Publicos"}
        )
        self.equipos, _ = ExpenseCategory.objects.get_or_create(
            slug="equipment",
            defaults={"name": "Equipos", "kind": ExpenseKind.INVESTMENT},
        )
        self.und, _ = UnitOfMeasure.objects.get_or_create(abbreviation="und", defaults={"name": "Unidad"})
        UnitOfMeasure.objects.get_or_create(abbreviation="kg", defaults={"name": "Kilogramos"})
        self.vino_gato = RawMaterial.objects.create(
            name="Vino Gato Negro Botella", business=self.frostbyte, unit=self.und,
            current_stock=Decimal("2"), cost_per_unit=Decimal("35000"),
        )
        self.vino_casillero = RawMaterial.objects.create(
            name="Vino Casillero del Diablo Botella", business=self.frostbyte, unit=self.und,
            current_stock=Decimal("1"), cost_per_unit=Decimal("60000"),
        )
        self.papas = RawMaterial.objects.create(
            name="Papas", business=self.food, unit=self.und,
            current_stock=Decimal("0"), cost_per_unit=Decimal("5000"),
        )
        config = AgentSettings.load()
        config.owner_phones = JAIME
        config.bookkeeping_phones = f"{JAIME},{EMPLEADA}"
        config.save()
        self.jaime = WhatsAppContact.objects.create(phone=JAIME, customer_name="Jaime")
        self.empleada = WhatsAppContact.objects.create(phone=EMPLEADA, profile_name="Lili")
        self.cliente = WhatsAppContact.objects.create(phone=CLIENTE)
        self.turn = TurnContext(phone_number_id="pn1", message_id="wamid.1")

    def _tools(self, contact):
        return {t.name: t for t in build_tools(contact, self.turn)}

    def _gasto(self, contact=None, **kwargs):
        args = {"descripcion": "Internet", "monto": 40000, "categoria": "utilities", **kwargs}
        return self._tools(contact or self.jaime)["anotar_gasto"].invoke(args)

    def _compra(self, items, contact=None, **kwargs):
        return self._tools(contact or self.jaime)["anotar_compra"].invoke({"items": items, **kwargs})


class PermisoTests(ContabilidadBase):
    def test_solo_los_numeros_autorizados_ven_las_tools(self):
        self.assertTrue(PROPIAS <= set(self._tools(self.jaime)))
        self.assertTrue(PROPIAS <= set(self._tools(self.empleada)))
        self.assertFalse(PROPIAS & set(self._tools(self.cliente)))

    def test_anotar_gastos_no_convierte_en_dueno(self):
        """La empleada anota plata, pero no toca stickers ni el tono."""
        tools = self._tools(self.empleada)
        self.assertNotIn("ajustar_tono", tools)
        self.assertNotIn("guardar_sticker", tools)
        self.assertNotIn("DUEÑO de Frostbyte", build_system_prompt(self.empleada, self.turn))

    def test_el_dueno_no_anota_si_no_esta_en_la_lista(self):
        config = AgentSettings.load()
        config.bookkeeping_phones = EMPLEADA
        config.save()
        self.assertIn("ajustar_tono", self._tools(self.jaime))
        self.assertFalse(PROPIAS & set(self._tools(self.jaime)))

    def test_se_reconoce_sin_indicativo_y_nunca_con_bsuid(self):
        config = AgentSettings.load()
        self.assertTrue(config.can_keep_books("3001112233"))
        self.assertTrue(config.can_keep_books("+57 300 111 2233"))
        self.assertFalse(config.can_keep_books(CLIENTE))
        self.assertFalse(config.can_keep_books("CO.2430294670795328"))

    def test_el_prompt_lleva_las_categorias_solo_para_quien_anota(self):
        suyo = build_system_prompt(self.empleada, self.turn)
        ajeno = build_system_prompt(self.cliente, self.turn)
        self.assertIn("ANOTAR GASTOS Y COMPRAS", suyo)
        self.assertIn("- payroll (Nomina, gasto): Pagos a empleados", suyo)
        self.assertIn("- equipment (Equipos, inversión)", suyo)
        self.assertIn("frostbyte-food", suyo)
        self.assertNotIn("ANOTAR GASTOS", ajeno)
        self.assertNotIn("{", suyo.split("ANOTAR GASTOS")[1], "quedó un placeholder")

    def test_las_tools_que_escriben_no_se_rehacen(self):
        """Si el turno se descartara y rehiciera, el gasto quedaría dos veces."""
        self.assertTrue(MUTATING <= MUTATING_TOOLS)


class GastoTests(ContabilidadBase):
    def test_queda_pagado_y_sale_en_gastos(self):
        salida = self._gasto(metodo_pago="Efectivo")
        gasto = OperationalExpense.objects.get()
        self.assertEqual(gasto.status, OperationalExpense.Status.PAID)
        self.assertIsNotNone(gasto.paid_at)
        self.assertEqual(gasto.amount, Decimal("40000"))
        self.assertEqual(gasto.category, self.servicios)
        self.assertEqual(gasto.business, self.frostbyte)
        self.assertEqual(gasto.expense_date, timezone.localdate())
        self.assertEqual(gasto.payment_method, "cash")
        self.assertIn("Anotado por WhatsApp: Jaime", gasto.notes)
        self.assertIn("$40.000", salida)
        entrada = BookkeepingEntry.objects.get()
        self.assertEqual(entrada.expense, gasto)
        self.assertIn(f"registro {entrada.pk}", salida)

    def test_la_inversion_la_hereda_de_la_categoria_o_la_dice_el_modelo(self):
        self._gasto(descripcion="Nevera nueva", monto=1800000, categoria="equipment")
        self._gasto(descripcion="Arreglo nevera", monto=90000, categoria="equipment", tipo="gasto")
        nueva, arreglo = (
            OperationalExpense.objects.get(description="Nevera nueva"),
            OperationalExpense.objects.get(description="Arreglo nevera"),
        )
        self.assertEqual(nueva.kind, ExpenseKind.INVESTMENT)
        self.assertEqual(arreglo.kind, ExpenseKind.OPERATIONAL)

    def test_el_negocio_y_la_fecha_de_ayer(self):
        ayer = timezone.localdate() - timedelta(days=1)
        self._gasto(negocio="frostbyte-food", fecha=ayer.isoformat())
        gasto = OperationalExpense.objects.get()
        self.assertEqual(gasto.business, self.food)
        self.assertEqual(gasto.expense_date, ayer)

    def test_no_anota_lo_que_no_cuadra(self):
        casos = [
            ({"monto": 40}, "faltan los"),
            ({"monto": 0}, "Falta el monto"),
            ({"categoria": "comida-del-perro"}, "no existe"),
            ({"negocio": "otro-local"}, "no existe"),
            ({"fecha": (timezone.localdate() + timedelta(days=2)).isoformat()}, "futura"),
            ({"fecha": "ayer"}, "AAAA-MM-DD"),
            ({"metodo_pago": "bitcoin"}, "no válido"),
            ({"descripcion": "  "}, "Falta qué se pagó"),
        ]
        for kwargs, esperado in casos:
            with self.subTest(kwargs=kwargs):
                self.assertIn(esperado, self._gasto(**kwargs))
        self.assertFalse(OperationalExpense.objects.exists())

    def test_una_descripcion_larga_no_tumba_el_gasto(self):
        self._gasto(descripcion="x" * 500)
        self.assertEqual(len(BookkeepingEntry.objects.get().summary), 500)

    def test_una_fecha_vieja_pide_confirmacion(self):
        vieja = (timezone.localdate() - timedelta(days=90)).isoformat()
        self.assertIn("confírmala", self._gasto(fecha=vieja))
        self.assertFalse(OperationalExpense.objects.exists())
        self._gasto(fecha=vieja, confirmar_fecha_vieja=True)
        self.assertTrue(OperationalExpense.objects.exists())


class CompraTests(ContabilidadBase):
    def test_buscar_insumo_lista_los_vinos_con_su_id(self):
        salida = self._tools(self.jaime)["buscar_insumo"].invoke({"nombre": "vinos"})
        self.assertIn(f"id {self.vino_gato.pk}: Vino Gato Negro Botella", salida)
        self.assertIn(f"id {self.vino_casillero.pk}", salida)
        self.assertNotIn("Papas", salida)

    def test_buscar_insumo_aguanta_un_error_de_tipeo(self):
        salida = self._tools(self.jaime)["buscar_insumo"].invoke({"nombre": "papaz"})
        self.assertIn("Papas", salida)

    def test_buscar_insumo_sin_nada_parecido(self):
        salida = self._tools(self.jaime)["buscar_insumo"].invoke({"nombre": "helicóptero"})
        self.assertIn("insumo nuevo", salida)

    def test_cuatro_vinos_a_120k_cada_uno(self):
        salida = self._compra([
            {"insumo_id": self.vino_gato.pk, "cantidad": 4, "precio_unitario": 120000},
        ], proveedor="Licorera")
        orden = PurchaseOrder.objects.get()
        self.assertEqual(orden.status, PurchaseOrder.Status.PURCHASED)
        self.assertIsNotNone(orden.purchased_at)
        self.assertEqual(orden.actual_total, Decimal("480000"))
        self.assertEqual(orden.business, self.frostbyte)
        self.vino_gato.refresh_from_db()
        self.assertEqual(self.vino_gato.current_stock, Decimal("6"))
        self.assertEqual(self.vino_gato.cost_per_unit, Decimal("120000"))
        self.assertEqual(self.vino_gato.supplier, "Licorera")
        self.assertIn("4 Vino Gato Negro Botella (und) x $120.000 = $480.000", salida)
        self.assertIn("Total $480.000", salida)
        self.assertFalse(OperationalExpense.objects.exists(), "una compra no es además un gasto")

    def test_el_precio_total_se_reparte_sin_que_el_modelo_divida(self):
        self._compra([{"insumo_id": self.vino_gato.pk, "cantidad": 4, "precio_total": 120000}])
        item = PurchaseOrder.objects.get().items.get()
        self.assertEqual(item.actual_unit_price, Decimal("30000"))
        self.assertEqual(PurchaseOrder.objects.get().actual_total, Decimal("120000"))

    def test_insumos_de_dos_negocios_quedan_en_dos_ordenes(self):
        salida = self._compra([
            {"insumo_id": self.vino_gato.pk, "cantidad": 1, "precio_unitario": 40000},
            {"insumo_id": self.papas.pk, "cantidad": 28, "precio_unitario": 5000},
        ])
        self.assertEqual(PurchaseOrder.objects.count(), 2)
        self.assertEqual(
            set(PurchaseOrder.objects.values_list("business__slug", flat=True)),
            {"frostbyte", "frostbyte-food"},
        )
        self.assertIn("Entre todo: $180.000", salida)
        self.assertEqual(BookkeepingEntry.objects.count(), 2)

    def test_un_insumo_nuevo_se_crea_con_su_unidad_y_negocio(self):
        self._compra(
            [{"insumo_nuevo": "Vino Santa Rita", "unidad": "und", "cantidad": 2, "precio_unitario": 45000}],
            negocio="frostbyte",
        )
        nuevo = RawMaterial.objects.get(name="Vino Santa Rita")
        self.assertEqual(nuevo.business, self.frostbyte)
        self.assertEqual(nuevo.current_stock, Decimal("2"))
        self.assertEqual(nuevo.cost_per_unit, Decimal("45000"))

    def test_una_compra_de_ayer_cuenta_en_ayer(self):
        """El análisis del mes ubica la compra por created_at."""
        ayer = timezone.localdate() - timedelta(days=1)
        self._compra(
            [{"insumo_id": self.papas.pk, "cantidad": 10, "precio_unitario": 5000}],
            fecha=ayer.isoformat(),
        )
        orden = PurchaseOrder.objects.get()
        self.assertEqual(timezone.localtime(orden.created_at).date(), ayer)
        self.assertEqual(timezone.localtime(orden.purchased_at).date(), ayer)
        # Y la planilla de recepción de Sanidad la pone en su día, no en hoy
        item = orden.items.get()
        self.assertEqual(timezone.localtime(item.comprado_en).date(), ayer)
        self.assertFalse(item.comprado_en_estimado)

    def test_no_anota_lo_que_no_cuadra(self):
        casos = [
            ([{"insumo_id": self.vino_gato.pk, "cantidad": 4}], "UN precio"),
            ([{"insumo_id": self.vino_gato.pk, "cantidad": 4, "precio_unitario": 1, "precio_total": 4}], "UN precio"),
            ([{"insumo_id": self.vino_gato.pk, "cantidad": 0, "precio_unitario": 120000}], "mayor que cero"),
            ([{"insumo_id": self.vino_gato.pk, "cantidad": 4, "precio_unitario": 12}], "faltan los miles"),
            ([{"insumo_id": 999999, "cantidad": 1, "precio_unitario": 5000}], "no existe"),
            ([{"cantidad": 1, "precio_unitario": 5000}], "falta el insumo_id"),
            ([{"insumo_nuevo": "Ron", "unidad": "barril", "cantidad": 1, "precio_unitario": 5000}], "no válida"),
        ]
        for items, esperado in casos:
            with self.subTest(items=items):
                self.assertIn(esperado, self._compra(items))
        self.assertFalse(PurchaseOrder.objects.exists())
        self.vino_gato.refresh_from_db()
        self.assertEqual(self.vino_gato.current_stock, Decimal("2"))

    def test_el_mismo_insumo_en_dos_renglones_suma_los_dos(self):
        self._compra([
            {"insumo_id": self.vino_gato.pk, "cantidad": 4, "precio_unitario": 120000},
            {"insumo_id": self.vino_gato.pk, "cantidad": 3, "precio_unitario": 110000},
        ])
        self.vino_gato.refresh_from_db()
        self.assertEqual(self.vino_gato.current_stock, Decimal("9"))
        self.assertEqual(PurchaseOrder.objects.get().actual_total, Decimal("810000"))

    def test_un_total_que_no_se_reparte_exacto_no_se_redondea(self):
        salida = self._compra([{"insumo_id": self.vino_gato.pk, "cantidad": 1000, "precio_total": 123456}])
        self.assertIn("precio_unitario", salida)
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_cantidades_con_mas_de_dos_decimales_se_rechazan(self):
        salida = self._compra([{"insumo_id": self.vino_gato.pk, "cantidad": 0.125, "precio_unitario": 100000}])
        self.assertIn("dos decimales", salida)
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_si_un_item_falla_no_queda_nada_a_medias(self):
        self._compra([
            {"insumo_id": self.vino_gato.pk, "cantidad": 4, "precio_unitario": 120000},
            {"insumo_id": 999999, "cantidad": 1, "precio_unitario": 5000},
        ])
        self.assertFalse(PurchaseOrder.objects.exists())


class AnularTests(ContabilidadBase):
    def test_anular_un_gasto_lo_cancela(self):
        self._gasto()
        entrada = BookkeepingEntry.objects.get()
        salida = self._tools(self.jaime)["anular_anotado"].invoke({"registro": entrada.pk})
        self.assertIn("Anulado", salida)
        self.assertEqual(OperationalExpense.objects.get().status, OperationalExpense.Status.CANCELLED)
        self.assertIn("ANULADO", self._tools(self.jaime)["ultimos_anotados"].invoke({}))

    def test_anular_una_compra_devuelve_el_stock(self):
        self._compra([{"insumo_id": self.vino_gato.pk, "cantidad": 4, "precio_unitario": 120000}])
        entrada = BookkeepingEntry.objects.get()
        self._tools(self.jaime)["anular_anotado"].invoke({"registro": entrada.pk})
        self.vino_gato.refresh_from_db()
        self.assertEqual(self.vino_gato.current_stock, Decimal("2"))
        self.assertEqual(PurchaseOrder.objects.get().status, PurchaseOrder.Status.CANCELLED)

    def test_anular_con_el_mismo_insumo_en_dos_renglones(self):
        self._compra([
            {"insumo_id": self.vino_gato.pk, "cantidad": 4, "precio_unitario": 120000},
            {"insumo_id": self.vino_gato.pk, "cantidad": 3, "precio_unitario": 110000},
        ])
        entrada = BookkeepingEntry.objects.get()
        self._tools(self.jaime)["anular_anotado"].invoke({"registro": entrada.pk})
        self.vino_gato.refresh_from_db()
        self.assertEqual(self.vino_gato.current_stock, Decimal("2"))

    def test_anular_devuelve_el_precio_anterior(self):
        self._compra([{"insumo_id": self.vino_gato.pk, "cantidad": 4, "precio_unitario": 120000}],
                     proveedor="Licorera")
        entrada = BookkeepingEntry.objects.get()
        self._tools(self.jaime)["anular_anotado"].invoke({"registro": entrada.pk})
        self.vino_gato.refresh_from_db()
        self.assertEqual(self.vino_gato.cost_per_unit, Decimal("35000"))
        self.assertEqual(self.vino_gato.supplier, "")

    def test_anular_no_pisa_el_precio_de_una_compra_posterior(self):
        self._compra([{"insumo_id": self.vino_gato.pk, "cantidad": 4, "precio_unitario": 120000}])
        mala = BookkeepingEntry.objects.get()
        self._compra([{"insumo_id": self.vino_gato.pk, "cantidad": 1, "precio_unitario": 38000}])
        self._tools(self.jaime)["anular_anotado"].invoke({"registro": mala.pk})
        self.vino_gato.refresh_from_db()
        self.assertEqual(self.vino_gato.cost_per_unit, Decimal("38000"))

    def _anular_ultimas(self, *entradas):
        for entrada in entradas:
            self._tools(self.jaime)["anular_anotado"].invoke({"registro": entrada.pk})
        self.vino_gato.refresh_from_db()
        return self.vino_gato.cost_per_unit

    def _comprar_vino(self, precio):
        self._compra([{"insumo_id": self.vino_gato.pk, "cantidad": 1, "precio_unitario": precio}])
        return BookkeepingEntry.objects.order_by("-pk").first()

    def test_dos_compras_al_mismo_precio_anular_la_primera_deja_la_segunda(self):
        a = self._comprar_vino(120000)
        self._comprar_vino(120000)
        self.assertEqual(self._anular_ultimas(a), Decimal("120000"))

    def test_anular_las_dos_en_orden_vuelve_al_precio_de_antes(self):
        a = self._comprar_vino(120000)
        b = self._comprar_vino(38000)
        self.assertEqual(self._anular_ultimas(a), Decimal("38000"))
        self.assertEqual(self._anular_ultimas(b), Decimal("35000"))

    def test_anular_las_dos_al_reves_tambien(self):
        a = self._comprar_vino(120000)
        b = self._comprar_vino(38000)
        self.assertEqual(self._anular_ultimas(b), Decimal("120000"))
        self.assertEqual(self._anular_ultimas(a), Decimal("35000"))

    def test_una_compra_de_ayer_anotada_despues_sigue_mandando(self):
        hoy = self._comprar_vino(120000)
        ayer = (timezone.localdate() - timedelta(days=1)).isoformat()
        self._compra(
            [{"insumo_id": self.vino_gato.pk, "cantidad": 1, "precio_unitario": 38000}], fecha=ayer
        )
        self.assertEqual(self._anular_ultimas(hoy), Decimal("38000"))

    def test_una_compra_suelta_del_panel_cuenta_como_vigente(self):
        from apps.inventory.models import PurchaseOrderItem

        chat = self._comprar_vino(120000)
        orden = PurchaseOrder.objects.create(business=self.frostbyte)
        fila = PurchaseOrderItem.objects.create(
            purchase_order=orden, raw_material=self.vino_gato,
            quantity_needed=1, estimated_unit_price=38000,
        )
        fila.mark_as_purchased(quantity=Decimal("1"), price=Decimal("38000"))
        self.assertEqual(self._anular_ultimas(chat), Decimal("38000"))

    def test_un_ajuste_a_mano_entre_dos_anuladas_se_conserva(self):
        a = self._comprar_vino(60000)
        self._anular_ultimas(a)
        RawMaterial.objects.filter(pk=self.vino_gato.pk).update(cost_per_unit=Decimal("50000"))
        b = self._comprar_vino(60000)
        self.assertEqual(self._anular_ultimas(b), Decimal("50000"))

    def test_un_ajuste_a_mano_al_mismo_precio_de_una_anulada_se_conserva(self):
        a = self._comprar_vino(120000)
        self._anular_ultimas(a)
        RawMaterial.objects.filter(pk=self.vino_gato.pk).update(cost_per_unit=Decimal("120000"))
        b = self._comprar_vino(38000)
        self.assertEqual(self._anular_ultimas(b), Decimal("120000"))

    def test_un_ajuste_a_mano_despues_de_la_compra_no_se_pisa(self):
        a = self._comprar_vino(120000)
        RawMaterial.objects.filter(pk=self.vino_gato.pk).update(cost_per_unit=Decimal("50000"))
        self.assertEqual(self._anular_ultimas(a), Decimal("50000"))

    def test_no_se_anula_lo_de_otro_ni_dos_veces(self):
        self._gasto(contact=self.empleada)
        entrada = BookkeepingEntry.objects.get()
        self.assertIn("No hay un registro", self._tools(self.jaime)["anular_anotado"].invoke({"registro": entrada.pk}))
        anular = self._tools(self.empleada)["anular_anotado"]
        anular.invoke({"registro": entrada.pk})
        self.assertIn("ya estaba anulado", anular.invoke({"registro": entrada.pk}))

    def test_lo_viejo_se_corrige_en_el_panel(self):
        self._gasto()
        entrada = BookkeepingEntry.objects.get()
        BookkeepingEntry.objects.filter(pk=entrada.pk).update(
            created_at=timezone.now() - timedelta(days=8)
        )
        salida = self._tools(self.jaime)["anular_anotado"].invoke({"registro": entrada.pk})
        self.assertIn("panel", salida)
        self.assertEqual(OperationalExpense.objects.get().status, OperationalExpense.Status.PAID)


class FotoDeFacturaTests(ContabilidadBase):
    def test_quien_anota_recibe_la_lectura_larga_de_la_factura(self):
        from apps.whatsapp.canal.worker import _resolve_media

        msg = {"text": "[imagen]", "media": {"kind": "image", "media_id": "m1", "caption": "la del D1"}}
        with patch("apps.whatsapp.canal.worker.wa_media.describe_image", return_value="FACTURA O RECIBO: ...") as vision, \
             patch("apps.whatsapp.canal.worker._keep_sticker_draft", return_value=None), \
             patch("django.conf.settings.OPENAI_API_KEY", "sk-test"):
            texto = _resolve_media(msg, "pn1", self.empleada)
            vision.assert_called_once_with("m1", "pn1", bookkeeping=True)
            self.assertIn("Te mandó una imagen", texto)
            self.assertIn("la del D1", texto)
            vision.reset_mock()
            _resolve_media(msg, "pn1", self.cliente)
            vision.assert_called_once_with("m1", "pn1", bookkeeping=False)


class ApiTests(ContabilidadBase):
    def test_los_numeros_se_editan_desde_el_panel_y_quedan_en_digitos(self):
        api = APIClient()
        api.force_authenticate(User.objects.create(username="dueno", email="d@x.com", role="admin"))
        resp = api.patch(
            "/api/v1/whatsapp/agent-settings/",
            {"bookkeeping_phones": "+57 316 427 7879, 300 999 8877"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["bookkeeping_phones"], "573164277879,3009998877")
        self.assertTrue(AgentSettings.load().can_keep_books(CLIENTE[:2] + "3009998877"))
        resp = api.patch("/api/v1/whatsapp/agent-settings/", {"bookkeeping_phones": "123"}, format="json")
        self.assertEqual(resp.status_code, 400)


class PesosTests(TestCase):
    def test_formato_colombiano(self):
        self.assertEqual(pesos(Decimal("480000")), "$480.000")
        self.assertEqual(pesos(Decimal("1234567.6")), "$1.234.568")
