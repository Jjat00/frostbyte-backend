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
        data = self._call().json()
        self._sent()
        url = f"{URL}{data['id']}/"
        # Otro celular que indique la misma mesa ve el estado, pero no la llave.
        self.assertNotIn("cancel_key", self._call().json())
        self.assertNotIn("cancel_key", self.cliente.get(url).json())
        self.assertEqual(self.cliente.delete(url, {}, format="json").status_code, 400)
        wrong = {"cancel_key": data["id"]}
        self.assertEqual(self.cliente.delete(url, wrong, format="json").status_code, 403)
        self.assertEqual(self._sent(), [])
        right = {"cancel_key": data["cancel_key"]}
        self.assertEqual(self.cliente.delete(url, right, format="json").json()["status"], "closed")
        self.assertTrue(all(n["silent"] for _, n in self._sent()))

    def test_pedir_y_cancelar_en_bucle_tiene_tope_aun_con_cuenta(self):
        customer = User.objects.create_user(username="c3", password="x", role="customer")
        client = self._as(customer)
        codes = []
        for _ in range(7):
            response = client.post(URL, {"table_number": 5, "floor": 2}, format="json")
            codes.append(response.status_code)
            if response.status_code == 201:
                data = response.json()
                client.delete(
                    f"{URL}{data['id']}/", {"cancel_key": data["cancel_key"]}, format="json"
                )
        self.assertEqual(codes, [201] * 5 + [429] * 2)

    def test_si_lo_toman_mientras_se_envia_ya_no_suena(self):
        pk = self._call().json()["id"]
        self._sent()
        TableCall.objects.update(next_notify_at=timezone.now())
        original = calls.subscriptions_on_duty

        def taken_meanwhile():
            TableCall.objects.update(taken_by=self.laura, taken_at=timezone.now(),
                                     closed_at=timezone.now())
            return original()

        with patch("apps.avisos.calls.subscriptions_on_duty", side_effect=taken_meanwhile):
            calls.notify_round(pk)
        self.assertEqual(self._sent(), [])

    def test_quien_deja_de_ser_del_equipo_no_recibe_mas(self):
        User.objects.filter(pk=self.pedro.pk).update(role="customer")
        self._call()
        self.assertEqual([name for name, _ in self._sent()], ["Laura"])

    def test_cerrar_desde_el_admin_de_django_tambien_termina_turnos(self):
        from django.contrib import admin

        store = StoreSettings.load()
        store.is_open = False
        form = type("Form", (), {"changed_data": ["is_open"]})()
        admin.site._registry[StoreSettings].save_model(None, store, form, True)
        self.assertFalse(Shift.active().exists())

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
    @patch("apps.whatsapp.avisos.resumenes.enviar_cierre")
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
