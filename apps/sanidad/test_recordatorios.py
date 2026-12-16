"""Jornada de 6 a. m. a 6 a. m., atrasos y recordatorios a la barra."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.orders.models import StoreStatusEvent
from apps.whatsapp.models import AgentSettings

from . import recordatorios
from . import resumen as calculos
from .models import AvisoSanidad, EquipoFrio, RegistroLimpieza, RegistroTemperatura, TareaLimpieza, jornada_de

BARRA = "573005554433"


def hora(dia, h, m=0):
    return timezone.make_aware(datetime(2026, 12, dia, h, m))


class Jornada(TestCase):
    def setUp(self):
        self.nevera = EquipoFrio.objects.get(nombre="Nevera de la barra (piso 2)")

    def test_la_madrugada_es_de_la_noche_anterior(self):
        self.assertEqual(jornada_de(hora(17, 1, 30)), date(2026, 12, 16))
        self.assertEqual(jornada_de(hora(17, 6)), date(2026, 12, 17))
        RegistroTemperatura.objects.create(
            equipo=self.nevera, temperatura=Decimal("4"), momento="cierre", registrado_en=hora(17, 1, 30)
        )
        fila = calculos.temperaturas_de_hoy(hora(17, 2))[0]
        self.assertTrue(fila["cierre"])
        fila = calculos.temperaturas_de_hoy(hora(17, 9))[0]
        self.assertFalse(fila["cierre"])

    def test_limpieza_diaria_hecha_a_la_1_am_cuenta_para_la_noche(self):
        tarea = TareaLimpieza.objects.filter(frecuencia="diaria").first()
        RegistroLimpieza.objects.create(tarea=tarea, hecho_en=hora(17, 1))
        self.assertNotIn(tarea.id, [t["id"] for t in calculos.limpieza_pendiente(hora(17, 3))])
        self.assertIn(tarea.id, [t["id"] for t in calculos.limpieza_pendiente(hora(17, 9))])


class Atrasos(TestCase):
    def setUp(self):
        self.nevera = EquipoFrio.objects.get(nombre="Nevera de la barra (piso 2)")
        EquipoFrio.objects.filter(pk=self.nevera.pk).update(created_at=hora(1, 12))
        TareaLimpieza.objects.update(created_at=hora(1, 12))
        self.diaria = TareaLimpieza.objects.filter(frecuencia="diaria").first()

    def test_dias_sin_temperatura_y_limpieza(self):
        ahora = hora(16, 12)
        RegistroTemperatura.objects.create(equipo=self.nevera, temperatura=4, momento="apertura", registrado_en=hora(15, 9))
        RegistroTemperatura.objects.create(equipo=self.nevera, temperatura=4, momento="cierre", registrado_en=hora(16, 1))
        r = calculos.atrasos(ahora)
        por_dia = {f["jornada"]: f["faltan"] for f in r["temperaturas"]}
        self.assertNotIn(date(2026, 12, 15), por_dia)  # apertura y cierre (a la 1 a. m.)
        self.assertEqual(por_dia[date(2026, 12, 14)], ["apertura", "cierre"])
        self.assertEqual(len(por_dia), 6)  # 9 al 14
        self.assertNotIn(date(2026, 12, 16), por_dia)  # hoy no es atraso
        dias = {f["desde"] for f in r["limpieza"] if f["tarea_id"] == self.diaria.id}
        self.assertEqual(len(dias), 7)

    def test_solo_desde_que_existe_y_solo_dias_que_abrio(self):
        EquipoFrio.objects.filter(pk=self.nevera.pk).update(created_at=hora(14, 15))
        TareaLimpieza.objects.update(created_at=hora(14, 15))
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(15, 17))
        StoreStatusEvent.objects.create(is_open=False, created_at=hora(16, 1))
        r = calculos.atrasos(hora(16, 12))
        self.assertEqual({f["jornada"] for f in r["temperaturas"]}, {date(2026, 12, 15)})
        self.assertEqual(
            {f["desde"] for f in r["limpieza"] if f["tarea_id"] == self.diaria.id}, {date(2026, 12, 15)}
        )

    def test_semanal_de_la_semana_pasada(self):
        semanal = TareaLimpieza.objects.get(nombre="Máquina de hielo")
        filas = [f for f in calculos.atrasos(hora(16, 12))["limpieza"] if f["tarea_id"] == semanal.id]
        self.assertEqual([(f["desde"], f["hasta"]) for f in filas], [(date(2026, 12, 7), date(2026, 12, 13))])
        RegistroLimpieza.objects.create(tarea=semanal, hecho_en=hora(10, 12))
        filas = [f for f in calculos.atrasos(hora(16, 12))["limpieza"] if f["tarea_id"] == semanal.id]
        self.assertEqual(filas, [])

    def test_va_en_el_resumen(self):
        r = calculos.resumen(hora(16, 12))
        self.assertEqual(r["jornada"], date(2026, 12, 16))
        self.assertIn("temperaturas", r["atrasos"])


@override_settings(SANIDAD_RECORDATORIOS_ENABLED=True, KAPSO_PHONE_NUMBER_IDS=["pn1"])
@patch("apps.whatsapp.kapso.send_text", return_value={"ok": True})
@patch("apps.whatsapp.kapso.send_template", return_value={"ok": True})
class Recordatorios(TestCase):
    def setUp(self):
        config = AgentSettings.load()
        config.sanitary_phones = BARRA
        config.save()
        self.nevera = EquipoFrio.objects.get(nombre="Nevera de la barra (piso 2)")

    def test_una_hora_despues_de_abrir_si_falta_la_apertura(self, plantilla, texto):
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 16))
        recordatorios.barrer(hora(16, 16, 30))
        plantilla.assert_not_called()
        recordatorios.barrer(hora(16, 17, 1))
        plantilla.assert_called_once()
        self.assertEqual(plantilla.call_args.args[1], BARRA)
        self.assertIn("temperatura al abrir de Nevera de la barra", plantilla.call_args.args[4][0])
        recordatorios.barrer(hora(16, 17, 2))  # no se repite
        plantilla.assert_called_once()
        texto.assert_not_called()

    def test_no_avisa_si_ya_se_anoto_ni_con_el_local_cerrado(self, plantilla, texto):
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 16))
        RegistroTemperatura.objects.create(equipo=self.nevera, temperatura=4, momento="apertura", registrado_en=hora(16, 16, 10))
        recordatorios.barrer(hora(16, 17, 5))
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(17, 16))
        StoreStatusEvent.objects.create(is_open=False, created_at=hora(17, 16, 30))
        recordatorios.barrer(hora(17, 17, 5))
        plantilla.assert_not_called()

    def test_al_cerrar_lo_que_falta(self, plantilla, texto):
        evento = StoreStatusEvent.objects.create(is_open=False, created_at=hora(17, 1))
        with patch("apps.sanidad.recordatorios.close_old_connections"), patch(
            "apps.sanidad.recordatorios.threading.Thread"
        ) as hilo:
            hilo.side_effect = lambda target, **kw: type("H", (), {"start": lambda self: target()})()
            recordatorios.al_cerrar(evento)
            recordatorios.al_cerrar(evento)
        plantilla.assert_called_once()
        mensaje = plantilla.call_args.args[4][0]
        self.assertIn("temperatura al cerrar", mensaje)
        self.assertIn("limpieza de", mensaje)
        self.assertEqual(AvisoSanidad.objects.get().jornada, date(2026, 12, 16))

    def test_plantilla_rechazada_va_como_texto(self, plantilla, texto):
        plantilla.return_value = None
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 16))
        recordatorios.barrer(hora(16, 17, 1))
        texto.assert_called_once()
        self.assertIn("Recordatorio de Sanidad", texto.call_args.args[2])

    def test_apagado_desde_frosty_o_sin_numeros(self, plantilla, texto):
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 16))
        config = AgentSettings.load()
        config.sanitary_reminders = False
        config.save()
        recordatorios.barrer(hora(16, 17, 1))
        config.sanitary_reminders = True
        config.sanitary_phones = ""
        config.save()
        recordatorios.barrer(hora(16, 17, 2))
        plantilla.assert_not_called()
        self.assertFalse(AvisoSanidad.objects.exists())

    @override_settings(SANIDAD_RECORDATORIOS_ENABLED=False)
    def test_apagado_por_defecto(self, plantilla, texto):
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 16))
        recordatorios.barrer(hora(16, 17, 1))
        plantilla.assert_not_called()
