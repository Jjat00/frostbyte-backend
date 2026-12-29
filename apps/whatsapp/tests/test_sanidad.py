"""Pruebas de temperaturas y limpieza anotadas por WhatsApp (sanidad.py).

Lo que no se puede romper: que un cliente no las vea, que alguien de la barra
las tenga sin tocar plata ni carta, que el fuera de rango pida la acción y la
guarde en el mismo registro, y que una tarea ambigua no deje evidencia de
algo que no se hizo.
"""

from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.sanidad.models import EquipoFrio, RegistroLimpieza, RegistroTemperatura

from apps.whatsapp.agente.turno import MUTATING_TOOLS, build_system_prompt
from apps.whatsapp.models import AgentSettings, WhatsAppContact
from apps.whatsapp.agente.roles import EQUIPO, rol_del_turno
from apps.whatsapp.agente.equipo.sanidad import MUTATING
from apps.whatsapp.agente.clientes.tools import TurnContext, build_tools

JAIME = "573164277879"
BARRA = "573005554433"
CLIENTE = "573009998877"

SANIDAD = {"anotar_temperatura", "anotar_limpieza", "pendientes_sanidad"}


class SanidadPorChat(TestCase):
    def setUp(self):
        config = AgentSettings.load()
        config.owner_phones = JAIME
        config.bookkeeping_phones = ""
        config.sanitary_phones = BARRA
        config.save()
        self.jaime = WhatsAppContact.objects.create(phone=JAIME, customer_name="Jaime")
        self.barra = WhatsAppContact.objects.create(phone=BARRA, profile_name="Lili")
        self.cliente = WhatsAppContact.objects.create(phone=CLIENTE)
        self.turn = TurnContext(phone_number_id="pn1", message_id="wamid.1")
        self.nevera = EquipoFrio.objects.get(nombre="Nevera de la barra (piso 2)")

    def _tools(self, contact):
        return {t.name: t for t in build_tools(contact, self.turn)}

    def test_quien_ve_las_tools(self):
        self.assertTrue(SANIDAD <= set(self._tools(self.jaime)))
        barra = set(self._tools(self.barra))
        self.assertTrue(SANIDAD <= barra)
        self.assertNotIn("anotar_gasto", barra)
        self.assertNotIn("cambiar_precio", barra)
        self.assertFalse(SANIDAD & set(self._tools(self.cliente)))
        self.assertEqual(rol_del_turno(self.barra), EQUIPO)
        self.assertIn("SANIDAD", build_system_prompt(self.barra, self.turn))

    def test_no_se_rehacen(self):
        self.assertTrue(MUTATING <= MUTATING_TOOLS)

    def test_si_sacan_el_numero_la_tool_se_niega(self):
        tool = self._tools(self.barra)["anotar_temperatura"]
        config = AgentSettings.load()
        config.sanitary_phones = ""
        config.save()
        tool.invoke({"temperatura": 4})
        self.assertFalse(RegistroTemperatura.objects.exists())

    def test_temperatura_con_un_solo_equipo_y_momento_por_la_hora(self):
        tool = self._tools(self.barra)["anotar_temperatura"]
        manana = timezone.make_aware(datetime(2026, 12, 16, 9, 0))
        with patch("apps.whatsapp.agente.equipo.sanidad.timezone.now", return_value=manana):
            respuesta = tool.invoke({"temperatura": 4})
        reg = RegistroTemperatura.objects.get()
        self.assertEqual((reg.equipo, reg.momento, reg.origen), (self.nevera, "apertura", "whatsapp"))
        self.assertEqual(reg.registrado_por_nombre, "Lili")
        self.assertNotIn("FUERA", respuesta)

    def test_a_la_1_am_sin_momento_es_cierre(self):
        tool = self._tools(self.barra)["anotar_temperatura"]
        madrugada = timezone.make_aware(datetime(2026, 12, 17, 1, 0))
        with patch("apps.whatsapp.agente.equipo.sanidad.timezone.now", return_value=madrugada):
            tool.invoke({"temperatura": 4})
        self.assertEqual(RegistroTemperatura.objects.get().momento, "cierre")

    def test_fuera_de_rango_pide_y_guarda_la_accion_en_el_mismo_registro(self):
        tool = self._tools(self.barra)["anotar_temperatura"]
        self.assertIn("FUERA DE RANGO", tool.invoke({"temperatura": 9}))
        tool.invoke({"temperatura": 9, "accion_correctiva": "Se cerró bien la puerta"})
        reg = RegistroTemperatura.objects.get()
        self.assertEqual(reg.accion_correctiva, "Se cerró bien la puerta")

    def test_la_barra_no_toca_la_lectura_de_otro(self):
        RegistroTemperatura.objects.create(equipo=self.nevera, temperatura=9, registrado_por_nombre="Admin")
        tool = self._tools(self.barra)["anotar_temperatura"]
        tool.invoke({"temperatura": 9, "accion_correctiva": "Puse hielo"})
        del_panel = RegistroTemperatura.objects.get(registrado_por_nombre="Admin")
        self.assertEqual(del_panel.accion_correctiva, "")
        self.assertEqual(RegistroTemperatura.objects.count(), 2)

    def test_otro_numero_no_completa_la_lectura_de_la_barra(self):
        self._tools(self.barra)["anotar_temperatura"].invoke({"temperatura": 9})
        self._tools(self.jaime)["anotar_temperatura"].invoke({"temperatura": 9, "accion_correctiva": "Nada"})
        de_la_barra = RegistroTemperatura.objects.get(contacto=self.barra)
        self.assertEqual(de_la_barra.accion_correctiva, "")

    def test_pasadas_dos_horas_no_completa(self):
        tool = self._tools(self.barra)["anotar_temperatura"]
        tool.invoke({"temperatura": 9})
        RegistroTemperatura.objects.update(registrado_en=timezone.now() - timedelta(hours=3))
        tool.invoke({"temperatura": 9, "accion_correctiva": "Tarde"})
        self.assertEqual(RegistroTemperatura.objects.count(), 2)

    def test_lectura_absurda_no_se_anota(self):
        tool = self._tools(self.barra)["anotar_temperatura"]
        self.assertIn("no parece", tool.invoke({"temperatura": 400}))
        self.assertFalse(RegistroTemperatura.objects.exists())

    def test_con_dos_equipos_pregunta_o_busca_por_nombre(self):
        EquipoFrio.objects.create(nombre="Congelador piso 3", tipo="congelador", piso=3)
        tool = self._tools(self.barra)["anotar_temperatura"]
        self.assertIn("¿Cuál", tool.invoke({"temperatura": 4}))
        tool.invoke({"temperatura": -19, "equipo": "congelador"})
        self.assertEqual(RegistroTemperatura.objects.get().equipo.nombre, "Congelador piso 3")

    def test_limpieza_anota_lo_claro_y_pregunta_lo_ambiguo(self):
        tool = self._tools(self.barra)["anotar_limpieza"]
        respuesta = tool.invoke({"tareas": ["baños", "máquina de hielo", "nevera", "terraza"]})
        anotadas = set(RegistroLimpieza.objects.values_list("tarea__nombre", flat=True))
        self.assertEqual(anotadas, {"Sanitarios, lavamanos y pisos", "Máquina de hielo"})
        self.assertIn("Pregunta cuál", respuesta)
        self.assertIn("No encontré: terraza", respuesta)

    def test_pendientes(self):
        texto = self._tools(self.barra)["pendientes_sanidad"].invoke({})
        self.assertIn("Temperatura de Nevera de la barra (piso 2)", texto)
        self.assertIn("Lavado y desinfección del tanque", texto)
