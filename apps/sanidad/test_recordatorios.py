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

    def abrir_todos_los_dias(self, desde=1, hasta=15):
        for d in range(desde, hasta + 1):
            StoreStatusEvent.objects.create(is_open=True, created_at=hora(d, 16))
            StoreStatusEvent.objects.create(is_open=False, created_at=hora(d, 23))

    def test_sin_registro_de_aperturas_no_hay_atrasos(self):
        r = calculos.atrasos(hora(16, 12))
        self.assertEqual((r["temperaturas"], r["limpieza"]), ([], []))
        self.assertTrue(r["sin_registro_de_aperturas"])

    def test_semana_cerrada_no_debe_la_limpieza_semanal(self):
        self.abrir_todos_los_dias(1, 6)
        semanal = TareaLimpieza.objects.get(nombre="Máquina de hielo")
        filas = [f for f in calculos.atrasos(hora(16, 12))["limpieza"] if f["tarea_id"] == semanal.id]
        self.assertEqual(filas, [])

    def test_cerrar_a_las_6_en_punto_no_abre_el_dia_siguiente(self):
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(14, 17))
        StoreStatusEvent.objects.create(is_open=False, created_at=hora(15, 6))
        self.assertEqual(calculos._jornadas_abiertas(date(2026, 12, 14), date(2026, 12, 15)), {date(2026, 12, 14)})
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(15, 16))
        StoreStatusEvent.objects.create(is_open=False, created_at=hora(16, 6, 1))
        self.assertEqual(
            calculos._jornadas_abiertas(date(2026, 12, 15), date(2026, 12, 16)),
            {date(2026, 12, 15), date(2026, 12, 16)},
        )

    def test_abierto_desde_antes_cuenta(self):
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(1, 16))  # nunca se cerró
        r = calculos.atrasos(hora(16, 12))
        self.assertTrue(r["temperaturas"])

    def test_dias_sin_temperatura_y_limpieza(self):
        self.abrir_todos_los_dias()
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
        self.abrir_todos_los_dias()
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
@patch("apps.whatsapp.canal.kapso.send_text", return_value={"ok": True})
@patch("apps.whatsapp.canal.kapso.send_template", return_value={"ok": True})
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
        ) as hilo, patch("django.utils.timezone.now", return_value=hora(17, 1)):
            hilo.side_effect = lambda target, **kw: type("H", (), {"start": lambda self: target()})()
            recordatorios.al_cerrar(evento)
            recordatorios.al_cerrar(evento)
        plantilla.assert_called_once()
        mensaje = plantilla.call_args.args[4][0]
        self.assertIn("temperatura al cerrar", mensaje)
        self.assertIn("limpieza de", mensaje)
        self.assertEqual(AvisoSanidad.objects.get().jornada, date(2026, 12, 16))

    def test_si_falla_se_reintenta_solo_a_quien_falto(self, plantilla, texto):
        config = AgentSettings.load()
        config.sanitary_phones = f"{BARRA},573001112233"
        config.save()
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 16))
        plantilla.side_effect = lambda pn, numero, *a: {"ok": True} if numero == BARRA else None
        texto.return_value = None
        recordatorios.barrer(hora(16, 17, 1))
        aviso = AvisoSanidad.objects.get()
        self.assertEqual((aviso.estado, aviso.entregados), ("fallido", BARRA))
        plantilla.reset_mock()
        recordatorios.barrer(hora(16, 17, 5))  # antes de 10 min: no
        plantilla.assert_not_called()
        plantilla.side_effect = None
        plantilla.return_value = {"ok": True}
        recordatorios.barrer(hora(16, 17, 12))
        self.assertEqual([c.args[1] for c in plantilla.call_args_list], ["573001112233"])
        self.assertEqual(AvisoSanidad.objects.get().estado, "enviado")
        recordatorios.barrer(hora(16, 17, 30))
        self.assertEqual(plantilla.call_count, 1)

    def test_maximo_tres_intentos(self, plantilla, texto):
        plantilla.return_value = None
        texto.return_value = None
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 16))
        for minuto in (1, 12, 23, 34, 45):
            recordatorios.barrer(hora(16, 17, minuto))
        self.assertEqual(plantilla.call_count, 3)

    def test_envio_que_quedo_a_medias_se_retoma(self, plantilla, texto):
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 16))
        AvisoSanidad.objects.create(jornada=date(2026, 12, 16), tipo="apertura", intentos=1, intentado_en=hora(16, 17))
        recordatorios.barrer(hora(16, 17, 5))
        plantilla.assert_not_called()
        recordatorios.barrer(hora(16, 17, 15))
        plantilla.assert_called_once()

    def test_reapertura_cuenta_desde_la_nueva(self, plantilla, texto):
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 10))
        StoreStatusEvent.objects.create(is_open=False, created_at=hora(16, 10, 20))
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 17))
        recordatorios.barrer(hora(16, 17, 30))
        plantilla.assert_not_called()
        recordatorios.barrer(hora(16, 18, 1))
        plantilla.assert_called_once()

    def test_cierre_fallido_se_reintenta_en_la_hora_siguiente(self, plantilla, texto):
        plantilla.return_value = None
        texto.return_value = None
        evento = StoreStatusEvent.objects.create(is_open=False, created_at=hora(17, 1))
        with patch("apps.sanidad.recordatorios.close_old_connections"), patch(
            "apps.sanidad.recordatorios.threading.Thread"
        ) as hilo, patch("django.utils.timezone.now", return_value=hora(17, 1)):
            hilo.side_effect = lambda target, **kw: type("H", (), {"start": lambda self: target()})()
            recordatorios.al_cerrar(evento)
        plantilla.return_value = {"ok": True}
        with patch("django.utils.timezone.now", return_value=hora(17, 1, 12)):
            recordatorios.barrer(hora(17, 1, 12))
        self.assertEqual(AvisoSanidad.objects.get().estado, "enviado")
        self.assertIn("temperatura al cerrar", plantilla.call_args.args[4][0])

    def test_reintento_de_cierre_no_reclama_lo_ya_anotado(self, plantilla, texto):
        plantilla.return_value = None
        texto.return_value = None
        evento = StoreStatusEvent.objects.create(is_open=False, created_at=hora(17, 1))
        with patch("apps.sanidad.recordatorios.close_old_connections"), patch(
            "apps.sanidad.recordatorios.threading.Thread"
        ) as hilo, patch("django.utils.timezone.now", return_value=hora(17, 1)):
            hilo.side_effect = lambda target, **kw: type("H", (), {"start": lambda self: target()})()
            recordatorios.al_cerrar(evento)
        RegistroTemperatura.objects.create(equipo=self.nevera, temperatura=4, momento="cierre", registrado_en=hora(17, 1, 5))
        for tarea in TareaLimpieza.objects.filter(frecuencia="diaria"):
            RegistroLimpieza.objects.create(tarea=tarea, hecho_en=hora(17, 1, 5))
        plantilla.reset_mock()
        plantilla.return_value = {"ok": True}
        recordatorios.barrer(hora(17, 1, 12))
        plantilla.assert_not_called()
        self.assertEqual(AvisoSanidad.objects.get().estado, "innecesario")

    def test_caida_a_medias_no_repite_a_quien_ya_le_llego(self, plantilla, texto):
        otro = "573001112233"
        config = AgentSettings.load()
        config.sanitary_phones = f"{BARRA},{otro}"
        config.save()
        StoreStatusEvent.objects.create(is_open=True, created_at=hora(16, 16))

        def envio(pn, numero, *a):
            if numero == BARRA:  # va segundo (orden por número): muere ahí
                raise SystemExit
            return {"ok": True}

        plantilla.side_effect = envio
        with self.assertRaises(SystemExit):
            recordatorios.barrer(hora(16, 17, 1))
        plantilla.reset_mock()
        plantilla.side_effect = None
        plantilla.return_value = {"ok": True}
        recordatorios.barrer(hora(16, 17, 12))
        self.assertEqual([c.args[1] for c in plantilla.call_args_list], [BARRA])

    def test_cierre_sin_pendientes_no_bloquea_un_cierre_posterior(self, plantilla, texto):
        RegistroTemperatura.objects.create(equipo=self.nevera, temperatura=4, momento="cierre", registrado_en=hora(16, 20))
        for tarea in TareaLimpieza.objects.filter(frecuencia="diaria"):
            RegistroLimpieza.objects.create(tarea=tarea, hecho_en=hora(16, 20))
        primero = StoreStatusEvent.objects.create(is_open=False, created_at=hora(16, 21))
        segundo = StoreStatusEvent.objects.create(is_open=False, created_at=hora(17, 2))
        with patch("apps.sanidad.recordatorios.close_old_connections"), patch(
            "apps.sanidad.recordatorios.threading.Thread"
        ) as hilo:
            hilo.side_effect = lambda target, **kw: type("H", (), {"start": lambda self: target()})()
            with patch("django.utils.timezone.now", return_value=hora(16, 21)):
                recordatorios.al_cerrar(primero)
            plantilla.assert_not_called()
            # Reabrieron, usaron la nevera de nuevo y se borró la limpieza (corrección del admin)
            RegistroLimpieza.objects.all().delete()
            with patch("django.utils.timezone.now", return_value=hora(17, 2)):
                recordatorios.al_cerrar(segundo)
                recordatorios.al_cerrar(segundo)
        plantilla.assert_called_once()
        self.assertIn("limpieza de", plantilla.call_args.args[4][0])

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
