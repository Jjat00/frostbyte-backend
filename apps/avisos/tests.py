import json
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric import ec
from django.test import TestCase, override_settings
from py_vapid import b64urlencode
from pywebpush import WebPushException
from rest_framework.test import APIClient

from apps.accounts.models import User

from . import push
from .models import PushSubscription

_number = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
_key = b64urlencode(_number.to_bytes(32, "big"))
PRIVATE_KEY = _key.decode() if isinstance(_key, bytes) else _key

ENDPOINT = "https://web.push.apple.com/abc123"
SUBSCRIPTION = {"endpoint": ENDPOINT, "keys": {"p256dh": "BPk-_a", "auth": "x_y-z"}}


@override_settings(VAPID_PRIVATE_KEY=PRIVATE_KEY, PUSH_APP_URL="https://frostbyte.com.co")
class AvisosTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="dueno", password="x", role="admin")
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def _subscribe(self, **changes):
        return self.client.post(
            "/api/v1/push/subscription/", {**SUBSCRIPTION, **changes}, format="json"
        )

    def _test(self, **data):
        return self.client.post(
            "/api/v1/push/test/", {"endpoint": ENDPOINT, **data}, format="json"
        )

    def test_entra_el_equipo_y_no_los_clientes(self):
        for role, expected in (("employee", 200), ("customer", 403)):
            user = User.objects.create_user(username=role, password="x", role=role)
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get("/api/v1/push/config/").status_code, expected)
        self.assertEqual(self._subscribe().status_code, 403)
        self.assertEqual(self._test().status_code, 403)

    def test_la_llave_publica_tiene_el_formato_que_pide_el_navegador(self):
        data = self.client.get("/api/v1/push/config/").json()
        self.assertTrue(data["enabled"])
        # 65 bytes sin comprimir en base64url sin relleno.
        self.assertEqual(len(data["public_key"]), 87)
        self.assertTrue(data["public_key"].startswith("B"))

    @override_settings(VAPID_PRIVATE_KEY="")
    def test_sin_llave_queda_apagado(self):
        self.assertFalse(self.client.get("/api/v1/push/config/").json()["enabled"])
        self.assertEqual(self._test().status_code, 503)

    def test_suscribirse_dos_veces_no_duplica_y_cambia_de_dueno(self):
        self.assertEqual(self._subscribe().status_code, 204)
        other = User.objects.create_user(username="otro", password="x", role="admin")
        self.client.force_authenticate(other)
        self.assertEqual(self._subscribe().status_code, 204)
        self.assertEqual(PushSubscription.objects.get().user, other)

    def test_rechaza_direcciones_que_no_son_de_un_servicio_de_push(self):
        for endpoint in (
            "http://web.push.apple.com/a",
            "https://localhost/a",
            "https://web.push.apple.com.malo.com/a",
            "https://web.push.apple.com:8443/a",
            "https://x@web.push.apple.com/a",
        ):
            self.assertEqual(self._subscribe(endpoint=endpoint).status_code, 400, endpoint)

    def test_solo_quita_su_propio_celular(self):
        self._subscribe()
        other = User.objects.create_user(username="otro", password="x", role="admin")
        self.client.force_authenticate(other)
        url = "/api/v1/push/subscription/"
        self.client.delete(url, {"endpoint": ENDPOINT}, format="json")
        self.assertEqual(PushSubscription.objects.count(), 1)
        self.client.force_authenticate(self.admin)
        self.client.delete(url, {"endpoint": ENDPOINT}, format="json")
        self.assertEqual(PushSubscription.objects.count(), 0)

    @patch("apps.avisos.push.webpush")
    def test_la_prueba_manda_un_mensaje_declarativo_urgente(self, webpush):
        self._subscribe()
        self.assertEqual(self._test().status_code, 200)
        kwargs = webpush.call_args.kwargs
        self.assertEqual(kwargs["headers"], {"Urgency": "high"})
        self.assertGreater(kwargs["ttl"], 0)
        message = json.loads(kwargs["data"])
        self.assertEqual(message["web_push"], 8030)
        self.assertEqual(
            message["notification"]["navigate"], "https://frostbyte.com.co/avisos"
        )
        self.assertIsNotNone(PushSubscription.objects.get().last_sent_at)

    @patch("apps.avisos.push.webpush")
    def test_una_suscripcion_muerta_se_borra(self, webpush):
        webpush.side_effect = WebPushException("x", response=Mock(status_code=410, text=""))
        self._subscribe()
        self.assertEqual(self._test().status_code, 410)
        self.assertFalse(PushSubscription.objects.exists())

    @patch("apps.avisos.push.webpush")
    def test_un_rechazo_no_borra_la_suscripcion(self, webpush):
        webpush.side_effect = WebPushException("x", response=Mock(status_code=403, text=""))
        self._subscribe()
        self.assertEqual(self._test().status_code, 502)
        self.assertTrue(PushSubscription.objects.exists())

    @patch("apps.avisos.views.threading.Timer")
    @patch("apps.avisos.push.webpush")
    def test_la_prueba_con_espera_se_programa(self, webpush, timer):
        self._subscribe()
        self.assertEqual(self._test(delay_minutes=20).status_code, 202)
        self.assertEqual(timer.call_args.args[0], 1200)
        webpush.assert_not_called()
        self.assertEqual(self._test(delay_minutes=7).status_code, 400)

    def test_el_mensaje_se_cifra_y_firma_de_verdad(self):
        """Sin simular pywebpush: solo se corta la salida a internet."""
        browser = ec.generate_private_key(ec.SECP256R1()).public_key()
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        def b64(raw):
            value = b64urlencode(raw)
            return value.decode() if isinstance(value, bytes) else value

        subscription = PushSubscription.objects.create(
            user=self.admin,
            endpoint=ENDPOINT,
            p256dh=b64(browser.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)),
            auth=b64(b"0" * 16),
        )
        with patch("pywebpush.requests.post", return_value=Mock(status_code=201)) as post:
            self.assertEqual(push.send(subscription, title="Hola", body="x"), (True, ""))
        headers = {k.lower(): v for k, v in post.call_args.kwargs["headers"].items()}
        self.assertTrue(headers["authorization"].startswith("vapid t="))
        self.assertEqual(headers["urgency"], "high")
        self.assertNotIn(b"Hola", post.call_args.kwargs["data"])
