import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.orders.models import StoreSettings, Table

from . import calls
from .models import PushSubscription, Shift, TableCall
from .tests import PRIVATE_KEY

URL = "/api/v1/table-calls/"


@override_settings(VAPID_PRIVATE_KEY=PRIVATE_KEY)
class LlamadosTests(TestCase):
    def setUp(self):
        # Los envíos van en hilos: aquí corren en línea y sin salir a internet.
        for target, kwargs in (
            ("apps.avisos.calls.background", {"side_effect": lambda fn, *args: fn(*args)}),
            ("apps.avisos.push.webpush", {}),
        ):
            patcher = patch(target, **kwargs)
            mock = patcher.start()
            self.addCleanup(patcher.stop)
        self.webpush = mock

        StoreSettings.objects.update_or_create(pk=1, defaults={"is_open": True, "table_calls_enabled": True})
        self.table, _ = Table.objects.update_or_create(
            table_number=5, floor=2, defaults={"table_name": "Mesa 5", "is_active": True}
        )
        self.laura = self._staff("Laura")
        self.pedro = self._staff("Pedro")
        self.descansa = self._staff("Ana", on_duty=False)
        self.cliente = APIClient()

    def _staff(self, name, on_duty=True):
        user = User.objects.create_user(
            username=f"{name}-login", password="x", role="employee", first_name=name
        )
        PushSubscription.objects.create(
            user=user, endpoint=f"https://web.push.apple.com/{name}", p256dh="p", auth="a"
        )
        if on_duty:
            Shift.objects.create(user=user)
        return user

    def _as(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def _call(self, **data):
        with self.captureOnCommitCallbacks(execute=True):
            return self.cliente.post(URL, {"table_number": 5, "floor": 2, **data}, format="json")

    def _sent(self):
        """[(nombre, notificación)] desde la última vez que se miró."""
        sent = [
            (
                c.kwargs["subscription_info"]["endpoint"].rsplit("/", 1)[1],
                json.loads(c.kwargs["data"])["notification"],
            )
            for c in self.webpush.call_args_list
        ]
        self.webpush.reset_mock()
        return sorted(sent, key=lambda item: item[0])

    def test_suena_a_todos_los_de_turno_y_a_nadie_mas(self):
        response = self._call()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["status"], "waiting")
        sent = self._sent()
        self.assertEqual([name for name, _ in sent], ["Laura", "Pedro"])
        self.assertEqual(sent[0][1]["title"], "Mesa 5, piso 2")
        self.assertFalse(sent[0][1]["silent"])

    def test_tocar_varias_veces_no_vuelve_a_sonar(self):
        first = self._call().json()
        self._sent()
        self.assertEqual(self._call().json()["id"], first["id"])
        self.assertEqual(self._sent(), [])
        self._as(self.laura).post(f"{URL}{first['id']}/take/")
        self._sent()
        # Recién tomado tampoco; pasado el minuto sí es un llamado nuevo.
        self.assertEqual(self._call().json()["taken_by"], "Laura")
        self.assertEqual(self._sent(), [])
        TableCall.objects.update(taken_at=timezone.now() - timedelta(minutes=2))
        self.assertNotEqual(self._call().json()["id"], first["id"])
        self.assertEqual(len(self._sent()), 2)

    def test_lo_toma_uno_solo_y_a_los_demas_se_les_avisa_en_silencio(self):
        pk = self._call().json()["id"]
        self._sent()
        self.assertEqual(self._as(self.laura).post(f"{URL}{pk}/take/").status_code, 200)
        ((name, notification),) = self._sent()
        self.assertEqual(name, "Pedro")
        self.assertEqual(notification["body"], "Ya va Laura.")
        self.assertTrue(notification["silent"])

        late = self._as(self.pedro).post(f"{URL}{pk}/take/")
        self.assertEqual((late.status_code, late.json()["detail"]), (409, "Ya va Laura."))
        # Repetir el propio toque no es un error.
        self.assertEqual(self._as(self.laura).post(f"{URL}{pk}/take/").status_code, 200)
        self.assertEqual(self._sent(), [])
        data = self.cliente.get(f"{URL}{pk}/").json()
        self.assertEqual((data["status"], data["taken_by"]), ("taken", "Laura"))

    def test_se_repite_hasta_el_tope_y_para_al_tomarlo(self):
        pk = self._call().json()["id"]
        self._sent()
        calls.sweep()
        self.assertEqual(self._sent(), [], "todavía no toca")
        for _ in range(calls.MAX_ROUNDS + 2):
            TableCall.objects.update(next_notify_at=timezone.now())
            calls.sweep()
        self.assertEqual(len(self._sent()), 2 * (calls.MAX_ROUNDS - 1))
        self.assertTrue(self.cliente.get(f"{URL}{pk}/").json()["unanswered"])
        self._as(self.laura).post(f"{URL}{pk}/take/")
        self._sent()
        calls.sweep()
        self.assertEqual(self._sent(), [])

    def test_un_llamado_viejo_vence_y_deja_pedir_otro(self):
        pk = self._call().json()["id"]
        TableCall.objects.update(created_at=timezone.now() - timedelta(minutes=11))
        self.assertEqual(self._as(self.laura).post(f"{URL}{pk}/take/").status_code, 409)
        self.assertEqual(self.cliente.get(f"{URL}{pk}/").json()["status"], "closed")
        self.assertNotEqual(self._call().json()["id"], pk)

    def test_el_cliente_cancela(self):
        pk = self._call().json()["id"]
        self._sent()
        self.assertEqual(self.cliente.delete(f"{URL}{pk}/").json()["status"], "closed")
        self.assertTrue(all(n["silent"] for _, n in self._sent()))

    def test_sin_nadie_en_turno_o_cerrado_no_se_ofrece(self):
        available = lambda: self.cliente.get(f"{URL}availability/").json()["available"]  # noqa: E731
        self.assertTrue(available())
        StoreSettings.objects.update(is_open=False)
        self.assertFalse(available())
        StoreSettings.objects.update(is_open=True)
        # Un turno que se quedó abierto desde ayer no cuenta.
        Shift.objects.update(started_at=timezone.now() - timedelta(hours=15))
        self.assertFalse(available())
        self.assertEqual(self._call().status_code, 409)
        self.assertFalse(TableCall.objects.exists())

    def test_apagado_solo_lo_ve_el_equipo_para_practicar(self):
        StoreSettings.objects.update(table_calls_enabled=False)
        customer = User.objects.create_user(username="c2", password="x", role="customer")
        for client in (self.cliente, self._as(customer)):
            self.assertFalse(client.get(f"{URL}availability/").json()["available"])
            response = client.post(URL, {"table_number": 5, "floor": 2}, format="json")
            self.assertEqual(response.status_code, 409)
        staff = self._as(self.laura)
        self.assertTrue(staff.get(f"{URL}availability/").json()["available"])
        with self.captureOnCommitCallbacks(execute=True):
            response = staff.post(URL, {"table_number": 5, "floor": 2}, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(self._sent()), 2)

    def test_solo_el_admin_activa_el_boton(self):
        url = "/api/v1/orders/store-settings/"
        StoreSettings.objects.update(table_calls_enabled=False)
        data = {"table_calls_enabled": True}
        self.assertEqual(self._as(self.laura).patch(url, data, format="json").status_code, 403)
        self.assertFalse(StoreSettings.load().table_calls_enabled)
        admin = self._as(User.objects.create_user(username="d", password="x", role="admin"))
        self.assertTrue(admin.patch(url, data, format="json").json()["table_calls_enabled"])
        self.assertTrue(StoreSettings.load().table_calls_enabled)
        bad = admin.patch(url, {"table_calls_enabled": "false"}, format="json")
        self.assertEqual(bad.status_code, 400)

    def test_mesa_inexistente(self):
        self.assertEqual(self._call(table_number=987).status_code, 404)

    def test_empezar_y_terminar_turno(self):
        client = self._as(self.descansa)
        for _ in range(2):
            self.assertEqual(client.post(f"{URL}shift/").status_code, 200)
        self.assertEqual(Shift.active().filter(user=self.descansa).count(), 1)
        data = client.get(f"{URL}team/").json()
        self.assertTrue(data["on_duty"])
        self.assertEqual(data["team"], ["Laura", "Pedro", "Ana"])
        client.delete(f"{URL}shift/")
        self.assertFalse(client.get(f"{URL}team/").json()["on_duty"])

    @patch("apps.sanidad.recordatorios.al_cerrar")
    @patch("apps.whatsapp.resumenes.enviar_cierre")
    def test_cerrar_el_local_termina_los_turnos(self, *_):
        self._call()
        response = self._as(self.laura).patch(
            "/api/v1/orders/store-settings/", {"is_open": False}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Shift.active().exists())
        self.assertFalse(TableCall.waiting().exists())

    def test_un_cliente_con_cuenta_no_ve_lo_del_equipo(self):
        customer = User.objects.create_user(username="c", password="x", role="customer")
        pk = self._call().json()["id"]
        for client in (self._as(customer), self.cliente):
            self.assertIn(client.get(f"{URL}team/").status_code, (401, 403))
            self.assertIn(client.post(f"{URL}shift/").status_code, (401, 403))
            self.assertIn(client.post(f"{URL}{pk}/take/").status_code, (401, 403))
