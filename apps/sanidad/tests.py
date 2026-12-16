"""Pruebas del módulo Sanidad.

Lo que no se puede romper: que un empleado anote pero no borre evidencia, que
un cliente no vea nada, que el fuera de rango se marque solo, que los
pendientes de hoy salgan bien en hora de Colombia, y que la planilla de
recepción traiga lo revisado al recibir.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import Business
from apps.inventory.models import PurchaseOrder, PurchaseOrderItem, RawMaterial, UnitOfMeasure

from . import resumen as calculos
from .models import (
    DocumentoPersonal,
    EquipoFrio,
    Manipulador,
    Mantenimiento,
    RegistroLimpieza,
    RegistroMantenimiento,
    RegistroTemperatura,
    SesionCapacitacion,
    TareaLimpieza,
)


class Base(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("jaime", password="x", role=User.Role.ADMIN)
        self.empleada = User.objects.create_user("lili", password="x", role=User.Role.EMPLOYEE)
        self.cliente = User.objects.create_user("cli", password="x", role=User.Role.CUSTOMER)
        self.nevera = EquipoFrio.objects.get(nombre="Nevera de la barra (piso 2)")
        self.api = APIClient()

    def como(self, user):
        self.api.force_authenticate(user)
        return self.api


class DatosIniciales(Base):
    def test_trae_mantenimientos_tareas_y_nevera(self):
        self.assertTrue(Mantenimiento.objects.filter(clave="lavado-tanque", frecuencia_dias=180).exists())
        self.assertGreaterEqual(TareaLimpieza.objects.count(), 10)
        self.assertEqual((self.nevera.temp_min, self.nevera.temp_max), (Decimal("2"), Decimal("6")))


class Permisos(Base):
    def test_cliente_no_ve_nada(self):
        r = self.como(self.cliente).get("/api/v1/sanidad/resumen/")
        self.assertEqual(r.status_code, 403)
        r = self.como(self.cliente).post(
            "/api/v1/sanidad/temperaturas/", {"equipo": self.nevera.id, "temperatura": "4"}
        )
        self.assertEqual(r.status_code, 403)

    def test_empleada_anota_pero_no_borra(self):
        r = self.como(self.empleada).post(
            "/api/v1/sanidad/temperaturas/",
            {"equipo": self.nevera.id, "temperatura": "4", "momento": "apertura"},
        )
        self.assertEqual(r.status_code, 201, r.content)
        reg = RegistroTemperatura.objects.get()
        self.assertEqual(reg.registrado_por, self.empleada)
        r = self.como(self.empleada).delete(f"/api/v1/sanidad/temperaturas/{reg.id}/")
        self.assertEqual(r.status_code, 403)
        r = self.como(self.admin).delete(f"/api/v1/sanidad/temperaturas/{reg.id}/")
        self.assertEqual(r.status_code, 204)

    def test_empleada_no_configura_equipos(self):
        r = self.como(self.empleada).post("/api/v1/sanidad/equipos/", {"nombre": "Congelador", "tipo": "congelador"})
        self.assertEqual(r.status_code, 403)
        r = self.como(self.admin).post(
            "/api/v1/sanidad/equipos/", {"nombre": "Congelador", "tipo": "congelador", "piso": 3}
        )
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["temp_max"], "-18.0")


class Temperaturas(Base):
    def test_fuera_de_rango_se_marca_solo(self):
        ok = RegistroTemperatura.objects.create(equipo=self.nevera, temperatura=Decimal("4"))
        mal = RegistroTemperatura.objects.create(equipo=self.nevera, temperatura=Decimal("8.5"))
        self.assertFalse(ok.fuera_de_rango)
        self.assertTrue(mal.fuera_de_rango)
        self.assertEqual(len(calculos.fuera_de_rango_sin_accion()), 1)
        mal.accion_correctiva = "Se ajustó el termostato"
        mal.save()
        self.assertEqual(calculos.fuera_de_rango_sin_accion(), [])

    def test_hoy_es_en_hora_de_colombia(self):
        # 23:30 de ayer en Colombia = 04:30 UTC de hoy: no cuenta para hoy.
        ahora = timezone.make_aware(datetime(2026, 12, 16, 10, 0))
        ayer_noche = timezone.make_aware(datetime(2026, 12, 15, 23, 30))
        RegistroTemperatura.objects.create(
            equipo=self.nevera, temperatura=Decimal("4"), momento="cierre", registrado_en=ayer_noche
        )
        RegistroTemperatura.objects.create(
            equipo=self.nevera, temperatura=Decimal("3"), momento="apertura", registrado_en=ahora
        )
        fila = calculos.temperaturas_de_hoy(ahora)[0]
        self.assertTrue(fila["apertura"])
        self.assertFalse(fila["cierre"])

    def test_listado_por_mes(self):
        RegistroTemperatura.objects.create(
            equipo=self.nevera, temperatura=Decimal("4"), registrado_en=timezone.make_aware(datetime(2026, 11, 30, 9))
        )
        RegistroTemperatura.objects.create(
            equipo=self.nevera, temperatura=Decimal("4"), registrado_en=timezone.make_aware(datetime(2026, 12, 1, 9))
        )
        r = self.como(self.empleada).get("/api/v1/sanidad/temperaturas/?mes=2026-12")
        self.assertEqual(len(r.json()), 1)
        r = self.como(self.empleada).get("/api/v1/sanidad/temperaturas/?mes=diciembre")
        self.assertEqual(r.status_code, 400)


class Limpieza(Base):
    def test_semanal_cuenta_desde_el_lunes(self):
        tarea = TareaLimpieza.objects.get(nombre="Máquina de hielo")
        miercoles = timezone.make_aware(datetime(2026, 12, 16, 12))
        lunes = timezone.make_aware(datetime(2026, 12, 14, 9))
        RegistroLimpieza.objects.create(tarea=tarea, hecho_en=lunes)
        pendientes = {t["id"] for t in calculos.limpieza_pendiente(miercoles)}
        self.assertNotIn(tarea.id, pendientes)
        domingo_antes = timezone.make_aware(datetime(2026, 12, 13, 9))
        RegistroLimpieza.objects.filter(tarea=tarea).update(hecho_en=domingo_antes)
        pendientes = {t["id"] for t in calculos.limpieza_pendiente(miercoles)}
        self.assertIn(tarea.id, pendientes)


class Personal(Base):
    def test_vigencias_por_defecto_y_alertas(self):
        lili = Manipulador.objects.create(nombre="Lili")
        hoy = timezone.localdate()
        medico = DocumentoPersonal.objects.create(manipulador=lili, tipo="certificado_medico", fecha=hoy)
        self.assertEqual(medico.vence, hoy + timedelta(days=365))
        DocumentoPersonal.objects.create(
            manipulador=lili, tipo="dotacion", fecha=hoy - timedelta(days=100)
        )
        alertas = {(a["tipo"], a["estado"]) for a in calculos.personal()}
        self.assertIn(("curso_manipulacion", "falta"), alertas)
        self.assertIn(("dotacion", "por_vencer"), alertas)
        self.assertNotIn(("certificado_medico", "falta"), alertas)


class Mantenimientos(Base):
    def test_proxima_fecha_y_estado(self):
        tanque = Mantenimiento.objects.get(clave="lavado-tanque")
        estados = {m["id"]: m["estado"] for m in calculos.mantenimientos()}
        self.assertEqual(estados[tanque.id], "sin_registro")
        RegistroMantenimiento.objects.create(mantenimiento=tanque, fecha=timezone.localdate() - timedelta(days=200))
        estados = {m["id"]: m["estado"] for m in calculos.mantenimientos()}
        self.assertEqual(estados[tanque.id], "vencido")
        r = self.como(self.admin).post(
            "/api/v1/sanidad/mantenimientos-registros/",
            {"mantenimiento": tanque.id, "fecha": str(timezone.localdate()), "realizado_por": "Aseo Ipiales"},
        )
        self.assertEqual(r.status_code, 201)
        estados = {m["id"]: m["estado"] for m in calculos.mantenimientos()}
        self.assertEqual(estados[tanque.id], "al_dia")


class Futuro(Base):
    def test_no_se_anota_nada_en_el_futuro(self):
        luego = timezone.now() + timedelta(days=60)
        tarea = TareaLimpieza.objects.first()
        alarma = Mantenimiento.objects.get(clave="prueba-alarma")
        api = self.como(self.empleada)
        casos = [
            ("temperaturas", {"equipo": self.nevera.id, "temperatura": "4", "momento": "apertura",
                              "registrado_en": luego.isoformat()}),
            ("limpiezas", {"tarea": tarea.id, "hecho_en": luego.isoformat()}),
            ("mantenimientos-registros", {"mantenimiento": alarma.id, "fecha": str(luego.date())}),
            ("capacitaciones", {"tema": "BPM", "fecha": str(luego.date()), "duracion_horas": "1"}),
        ]
        for ruta, datos in casos:
            r = api.post(f"/api/v1/sanidad/{ruta}/", datos, format="json")
            self.assertEqual(r.status_code, 400, (ruta, r.content))

    def test_registros_futuros_viejos_no_cuentan_como_hechos(self):
        luego = timezone.now() + timedelta(days=60)
        RegistroTemperatura.objects.create(equipo=self.nevera, temperatura=4, momento="apertura", registrado_en=luego)
        tarea = TareaLimpieza.objects.filter(frecuencia="diaria").first()
        RegistroLimpieza.objects.create(tarea=tarea, hecho_en=luego)
        alarma = Mantenimiento.objects.get(clave="prueba-alarma")
        RegistroMantenimiento.objects.create(mantenimiento=alarma, fecha=luego.date())
        fila = next(f for f in calculos.temperaturas_de_hoy() if f["equipo_id"] == self.nevera.id)
        self.assertFalse(fila["apertura"])
        self.assertIn(tarea.id, [t["id"] for t in calculos.limpieza_pendiente()])
        self.assertIsNone(alarma.proxima_fecha())


class Capacitacion(Base):
    def test_empleada_anota_sesion_pero_no_la_corrige(self):
        persona = Manipulador.objects.create(nombre="Lili")
        hoy = str(timezone.localdate())
        r = self.como(self.empleada).post(
            "/api/v1/sanidad/capacitaciones/",
            {"tema": "Lavado de manos", "fecha": hoy, "duracion_horas": "1", "asistentes": [persona.id]},
            format="json",
        )
        self.assertEqual(r.status_code, 201, r.content)
        url = f"/api/v1/sanidad/capacitaciones/{r.json()['id']}/"
        self.assertEqual(self.como(self.empleada).patch(url, {"tema": "x"}, format="json").status_code, 403)
        self.assertEqual(self.como(self.empleada).delete(url).status_code, 403)
        self.assertEqual(self.como(self.admin).delete(url).status_code, 204)

    def test_duracion_tiene_que_ser_positiva(self):
        hoy = str(timezone.localdate())
        for quien in (self.empleada, self.admin):
            for horas in ("0", "-1"):
                r = self.como(quien).post(
                    "/api/v1/sanidad/capacitaciones/", {"tema": "BPM", "fecha": hoy, "duracion_horas": horas},
                    format="json",
                )
                self.assertEqual(r.status_code, 400, (quien, horas))
        r = self.como(self.empleada).post(
            "/api/v1/sanidad/capacitaciones/", {"tema": "BPM", "fecha": hoy, "duracion_horas": "0.5"}, format="json"
        )
        self.assertEqual(r.status_code, 201)
        url = f"/api/v1/sanidad/capacitaciones/{r.json()['id']}/"
        self.assertEqual(self.como(self.admin).patch(url, {"duracion_horas": "-2"}, format="json").status_code, 400)
        self.assertEqual(calculos.capacitacion()["horas"], 0.5)

    def test_suma_horas_del_ano(self):
        lili = Manipulador.objects.create(nombre="Lili")
        r = self.como(self.admin).post(
            "/api/v1/sanidad/capacitaciones/",
            {"tema": "Lavado de manos", "fecha": str(timezone.localdate()), "duracion_horas": "2", "asistentes": [lili.id]},
            format="json",
        )
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["asistentes_nombres"], ["Lili"])
        self.assertEqual(calculos.capacitacion()["horas"], 2.0)


class Recepcion(Base):
    def setUp(self):
        super().setUp()
        negocio, _ = Business.objects.get_or_create(slug="frostbyte", defaults={"name": "Frostbyte"})
        und, _ = UnitOfMeasure.objects.get_or_create(abbreviation="und", defaults={"name": "Unidad"})
        self.leche = RawMaterial.objects.create(name="Leche", business=negocio, unit=und, cost_per_unit=4000)
        self.orden = PurchaseOrder.objects.create(
            business=negocio, status="purchased", purchased_at=timezone.make_aware(datetime(2026, 12, 10, 9))
        )
        self.item = PurchaseOrderItem.objects.create(
            purchase_order=self.orden, raw_material=self.leche, quantity_needed=6,
            quantity_purchased=6, estimated_unit_price=4000, actual_unit_price=4000, is_purchased=True,
        )

    def test_anotar_recepcion_y_planilla(self):
        r = self.como(self.admin).patch(
            f"/api/v1/inventory/purchase-orders/{self.orden.id}/items/{self.item.id}/recepcion/",
            {"lote": "L123", "fecha_vencimiento": "2026-12-20", "temperatura_recepcion": "3.5",
             "empaque_ok": True, "aceptado": True, "recibido_por": "Lili"},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.content)
        self.item.refresh_from_db()
        self.assertEqual(self.item.lote, "L123")
        self.assertIsNotNone(self.item.recibido_en)
        r = self.como(self.empleada).get("/api/v1/sanidad/planillas/recepcion/?mes=2026-12")
        fila = r.json()[0]
        self.assertEqual((fila["insumo"], fila["lote"], fila["revisado"]), ("Leche", "L123", True))

    def test_item_comprado_en_orden_pendiente_sale_en_la_planilla(self):
        self.orden.purchased_at = None
        self.orden.status = "pending"
        self.orden.save()
        mes = timezone.localdate().strftime("%Y-%m")
        r = self.como(self.empleada).get(f"/api/v1/sanidad/planillas/recepcion/?mes={mes}")
        self.assertEqual([f["insumo"] for f in r.json()], ["Leche"])

    def test_empleada_registra_mantenimiento_pero_no_lo_borra(self):
        alarma = Mantenimiento.objects.get(clave="prueba-alarma")
        r = self.como(self.empleada).post(
            "/api/v1/sanidad/mantenimientos-registros/",
            {"mantenimiento": alarma.id, "fecha": str(timezone.localdate())},
        )
        self.assertEqual(r.status_code, 201)
        r = self.como(self.empleada).delete(f"/api/v1/sanidad/mantenimientos-registros/{r.json()['id']}/")
        self.assertEqual(r.status_code, 403)

    def test_la_fecha_de_compra_no_se_mueve(self):
        """Comprado en noviembre, revisado en diciembre y orden cerrada en enero:
        sigue en la planilla de noviembre."""
        noviembre = timezone.make_aware(datetime(2026, 11, 30, 22, 30))  # hora de Colombia
        self.orden.purchased_at = None
        self.orden.status = "pending"
        self.orden.save()
        PurchaseOrderItem.objects.filter(pk=self.item.pk).update(comprado_en=noviembre)
        url = f"/api/v1/inventory/purchase-orders/{self.orden.id}/items/{self.item.id}/recepcion/"
        self.como(self.admin).patch(url, {"lote": "L9"}, format="json")
        self.orden.purchased_at = timezone.make_aware(datetime(2027, 1, 5, 10))
        self.orden.status = "purchased"
        self.orden.save()
        self.item.refresh_from_db()
        self.item.notes = "editado"
        self.item.save()
        planilla = "/api/v1/sanidad/planillas/recepcion/?mes="
        self.assertEqual([f["insumo"] for f in self.como(self.empleada).get(planilla + "2026-11").json()], ["Leche"])
        self.assertEqual(self.como(self.empleada).get(planilla + "2026-12").json(), [])
        self.assertEqual(self.como(self.empleada).get(planilla + "2027-01").json(), [])

    def test_recepcion_a_medias_es_borrador(self):
        url = f"/api/v1/inventory/purchase-orders/{self.orden.id}/items/{self.item.id}/recepcion/"
        self.como(self.admin).patch(url, {}, format="json")
        self.como(self.admin).patch(url, {"lote": "L1", "aceptado": True}, format="json")
        self.item.refresh_from_db()
        self.assertIsNone(self.item.recibido_en)
        fila = self.como(self.empleada).get("/api/v1/sanidad/planillas/recepcion/?mes=2026-12").json()[0]
        self.assertFalse(fila["revisado"])
        self.como(self.admin).patch(url, {"empaque_ok": False, "recibido_por": "Lili"}, format="json")
        self.item.refresh_from_db()
        self.assertIsNotNone(self.item.recibido_en)

    def test_relleno_de_compras_viejas_queda_estimado_y_el_admin_lo_confirma(self):
        from importlib import import_module

        from django.apps import apps as registro

        migracion = import_module("apps.inventory.migrations.0005_purchaseorderitem_comprado_en")
        self.orden.purchased_at = None
        self.orden.status = "pending"
        self.orden.save()
        noviembre = timezone.make_aware(datetime(2026, 11, 25, 10))
        PurchaseOrderItem.objects.filter(pk=self.item.pk).update(comprado_en=None, created_at=noviembre)
        migracion.rellenar_comprado_en(registro, None)
        migracion.rellenar_comprado_en(registro, None)  # idempotente
        self.item.refresh_from_db()
        self.assertEqual(self.item.comprado_en, noviembre)
        self.assertTrue(self.item.comprado_en_estimado)
        fila = self.como(self.empleada).get("/api/v1/sanidad/planillas/recepcion/?mes=2026-11").json()[0]
        self.assertTrue(fila["fecha_estimada"])
        url = f"/api/v1/inventory/purchase-orders/{self.orden.id}/items/{self.item.id}/recepcion/"
        # Editar otra cosa no confirma la fecha
        self.como(self.admin).patch(url, {"lote": "L5"}, format="json")
        self.item.refresh_from_db()
        self.assertTrue(self.item.comprado_en_estimado)
        # Confirmar el mismo día, sin cambiarlo
        r = self.como(self.admin).patch(url, {"fecha_compra": "2026-11-25"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        fila = self.como(self.empleada).get("/api/v1/sanidad/planillas/recepcion/?mes=2026-11").json()[0]
        self.assertFalse(fila["fecha_estimada"])
        self.assertEqual(self.como(self.empleada).patch(url, {"fecha_compra": "2026-11-25"}, format="json").status_code, 403)

    def test_corregir_la_fecha_a_hoy_temprano_no_es_futuro(self):
        url = f"/api/v1/inventory/purchase-orders/{self.orden.id}/items/{self.item.id}/recepcion/"
        PurchaseOrderItem.objects.filter(pk=self.item.pk).update(comprado_en_estimado=True)
        for hora, minuto in ((0, 5), (9, 0)):
            ahora = timezone.make_aware(datetime(2026, 12, 16, hora, minuto))
            with patch("django.utils.timezone.now", return_value=ahora):
                r = self.como(self.admin).patch(url, {"fecha_compra": "2026-12-16"}, format="json")
                self.assertEqual(r.status_code, 200, r.content)
                r = self.como(self.admin).patch(url, {"fecha_compra": "2026-12-17"}, format="json")
                self.assertEqual(r.status_code, 400)
            self.item.refresh_from_db()
            self.assertEqual(timezone.localtime(self.item.comprado_en).date(), date(2026, 12, 16))
        # Un día pasado en el límite del mes sigue en su día colombiano
        self.como(self.admin).patch(url, {"fecha_compra": "2026-11-30"}, format="json")
        self.item.refresh_from_db()
        self.assertEqual(timezone.localtime(self.item.comprado_en).date(), date(2026, 11, 30))

    def test_insumos_por_vencer(self):
        self.item.fecha_vencimiento = timezone.localdate() + timedelta(days=3)
        self.item.save()
        self.assertEqual(calculos.insumos_por_vencer()[0]["insumo"], "Leche")
        self.item.aceptado = False
        self.item.save()
        self.assertEqual(calculos.insumos_por_vencer(), [])
