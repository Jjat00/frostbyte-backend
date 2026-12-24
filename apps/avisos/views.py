import threading
from datetime import timedelta

from django.db import close_old_connections
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from apps.accounts.permissions import IsStaffMember

from . import push
from .models import PushSubscription
from .serializers import EndpointSerializer, SubscriptionSerializer, TestSerializer

# Más que en un aviso real: en la prueba interesa ver el que llega tarde.
TEST_TTL = 30 * 60

ERRORS = {
    "expired": "Este celular ya no está suscrito. Activa los avisos otra vez.",
    "rejected": "El servicio de avisos rechazó el envío.",
    "unreachable": "No se pudo contactar al servicio de avisos.",
    "error": "No se pudo enviar el aviso.",
}


class TestThrottle(UserRateThrottle):
    scope = "push_test"
    rate = "30/hour"


class PushView(APIView):
    """Base de los avisos: para el equipo, nunca para clientes con cuenta."""

    permission_classes = [IsStaffMember]


class ConfigView(PushView):
    def get(self, request):
        enabled = push.is_configured()
        return Response(
            {"enabled": enabled, "public_key": push.public_key() if enabled else None}
        )


class SubscriptionView(PushView):
    """Registra (POST) o quita (DELETE) el celular desde el que se llama."""

    def post(self, request):
        serializer = SubscriptionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        PushSubscription.objects.update_or_create(
            endpoint=data["endpoint"],
            defaults={
                "user": request.user,
                "p256dh": data["keys"]["p256dh"],
                "auth": data["keys"]["auth"],
                "user_agent": request.headers.get("User-Agent", "")[:300],
            },
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    def delete(self, request):
        serializer = EndpointSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        request.user.push_subscriptions.filter(
            endpoint=serializer.validated_data["endpoint"]
        ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _send_test(subscription):
    now = timezone.localtime()
    hour = now.strftime("%I:%M:%S").lstrip("0")
    period = "a. m." if now.hour < 12 else "p. m."
    return push.send(
        subscription,
        title="Prueba de Frostbyte",
        # Con la hora de salida se ve de un vistazo cuánto se demoró en llegar.
        body=f"Salió a las {hour} {period}",
        path="/avisos",
        tag="prueba",
        ttl=TEST_TTL,
    )


def _send_test_later(subscription_id):
    try:
        subscription = PushSubscription.objects.filter(pk=subscription_id).first()
        if subscription is not None:
            _send_test(subscription)
    finally:
        close_old_connections()


class TestView(PushView):
    """Manda un aviso de prueba solo al celular que lo pide."""

    throttle_classes = [TestThrottle]

    def post(self, request):
        serializer = TestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not push.is_configured():
            return Response(
                {"detail": "Los avisos no están configurados en el servidor."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        subscription = request.user.push_subscriptions.filter(
            endpoint=serializer.validated_data["endpoint"]
        ).first()
        if subscription is None:
            return Response({"detail": ERRORS["expired"], "code": "expired"}, status=410)

        minutes = serializer.validated_data["delay_minutes"]
        if minutes:
            # En memoria: si el servidor se reinicia antes, la prueba se pierde.
            timer = threading.Timer(minutes * 60, _send_test_later, args=[subscription.pk])
            timer.daemon = True
            timer.start()
            return Response({"send_at": timezone.now() + timedelta(minutes=minutes)}, status=202)

        ok, reason = _send_test(subscription)
        if not ok:
            code = 410 if reason == "expired" else 502
            return Response({"detail": ERRORS[reason], "code": reason}, status=code)
        return Response({"send_at": timezone.now()})
