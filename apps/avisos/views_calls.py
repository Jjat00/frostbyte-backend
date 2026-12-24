from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from apps.accounts.permissions import IsStaffMember
from apps.orders.models import StoreSettings, Table

from . import calls
from .models import Shift, TableCall
from .serializers import CancelSerializer, TableCallSerializer

# Con alguien en camino, tocar otra vez no vuelve a sonar.
COOLDOWN = timedelta(minutes=1)
# Pedir y cancelar en bucle haría sonar los celulares sin parar.
TABLE_LIMIT, TABLE_WINDOW = 5, timedelta(minutes=10)
# Lo que el equipo ve como "recién tomado".
RECENT = timedelta(minutes=15)


class CallThrottle(SimpleRateThrottle):
    """Tope por IP, con o sin cuenta. Generoso: todos los clientes comparten el
    WiFi del local. La insistencia la frena el tope por mesa."""

    scope = "table_call"
    rate = "200/hour"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class PublicView(APIView):
    # Sin autenticación: el cliente entra por el QR y no tiene sesión.
    authentication_classes = []
    permission_classes = [AllowAny]


def _public(call):
    return {
        "id": str(call.pk),
        "status": call.status,
        "taken_by": calls.display_name(call.taken_by) if call.taken_at else None,
        "taken_seconds_ago": int((timezone.now() - call.taken_at).total_seconds())
        if call.taken_at
        else None,
        # Ya sonó todas las veces: mejor que se acerque a la barra.
        "unanswered": call.status != "taken" and call.rounds >= calls.MAX_ROUNDS,
    }


class StaffAwareView(APIView):
    """Pública, pero reconoce al equipo si manda su sesión (para practicar)."""

    permission_classes = [AllowAny]


class AvailabilityView(StaffAwareView):
    def get(self, request):
        return Response({"available": calls.is_available(request.user)})


class CreateCallView(StaffAwareView):
    throttle_classes = [CallThrottle]

    def post(self, request):
        serializer = TableCallSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        table = get_object_or_404(Table, is_active=True, **serializer.validated_data)
        with transaction.atomic():
            # Con la configuración bloqueada, apagar el botón y crear un llamado
            # nunca se cruzan, y dos toques de la misma mesa van en fila.
            StoreSettings.load()
            StoreSettings.objects.select_for_update().get(pk=1)
            return self._create(request, table)

    def _create(self, request, table):
        if not calls.is_available(request.user):
            return Response(
                {"detail": "Ahora no podemos avisar al equipo. Acércate a la barra."}, status=409
            )
        TableCall.close_expired()
        now = timezone.now()
        current = (
            table.calls.filter(Q(closed_at__isnull=True) | Q(taken_at__gt=now - COOLDOWN))
            .order_by("-created_at")
            .first()
        )
        if current is not None:
            return Response(_public(current), status=200)
        if table.calls.filter(created_at__gt=now - TABLE_WINDOW).count() >= TABLE_LIMIT:
            return Response(
                {"detail": "Ya avisamos varias veces. Acércate a la barra, por favor."}, status=429
            )
        call = table.calls.create(created_at=now, next_notify_at=now)
        transaction.on_commit(lambda: calls.background(calls.notify_round, call.pk))
        # La llave para cancelar va solo a quien lo pidió, no a quien se suma.
        return Response({**_public(call), "cancel_key": str(call.cancel_key)}, status=201)


class PublicCallView(PublicView):
    def get_call(self, pk):
        return get_object_or_404(TableCall.objects.select_related("table", "taken_by"), pk=pk)

    def get(self, request, pk):
        return Response(_public(self.get_call(pk)))

    def delete(self, request, pk):
        call = self.get_call(pk)
        serializer = CancelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if serializer.validated_data["cancel_key"] != call.cancel_key:
            return Response({"detail": "Solo quien pidió atención puede cancelar."}, status=403)
        calls.cancel(call)
        return Response(_public(call))


def _for_staff(call, user):
    return {
        "id": str(call.pk),
        "tag": call.tag,
        "table": call.table.table_name,
        "floor": call.table.floor,
        "created_at": call.created_at,
        "status": call.status,
        "taken_at": call.taken_at,
        "taken_by": calls.display_name(call.taken_by) if call.taken_at else None,
        "mine": call.taken_by_id == user.pk,
    }


class TeamView(APIView):
    """Lo que ve el equipo: si está en turno, quién más está y los llamados."""

    permission_classes = [IsStaffMember]

    def get(self, request):
        shifts = list(Shift.active().select_related("user").order_by("started_at"))
        items = TableCall.objects.select_related("table", "taken_by")
        waiting = items.filter(pk__in=TableCall.waiting().values("pk")).order_by("created_at")
        taken = items.filter(taken_at__gt=timezone.now() - RECENT).order_by("-taken_at")[:10]
        return Response(
            {
                "on_duty": any(shift.user_id == request.user.pk for shift in shifts),
                "team": [calls.display_name(s.user) if s.user.first_name else s.user.username
                         for s in shifts],
                "waiting": [_for_staff(call, request.user) for call in waiting],
                "taken": [_for_staff(call, request.user) for call in taken],
            }
        )


class ShiftView(APIView):
    """Empieza (POST) o termina (DELETE) el turno de quien llama."""

    permission_classes = [IsStaffMember]

    def post(self, request):
        if not Shift.active().filter(user=request.user).exists():
            now = timezone.now()
            # Uno viejo que nadie cerró impediría abrir el de hoy.
            request.user.shifts.filter(ended_at__isnull=True).update(ended_at=now)
            try:
                with transaction.atomic():
                    request.user.shifts.create(started_at=now)
            except IntegrityError:
                pass  # Doble toque: el turno ya quedó abierto.
        return Response({"on_duty": True})

    def delete(self, request):
        request.user.shifts.filter(ended_at__isnull=True).update(ended_at=timezone.now())
        return Response({"on_duty": False})


class TakeCallView(APIView):
    permission_classes = [IsStaffMember]

    def post(self, request, pk):
        call = get_object_or_404(TableCall.objects.select_related("table"), pk=pk)
        if calls.take(call, request.user) or call.taken_by_id == request.user.pk:
            return Response(_for_staff(call, request.user))
        detail = (
            f"Ya va {calls.display_name(call.taken_by)}."
            if call.taken_at
            else "Ese llamado ya se cerró."
        )
        return Response({"detail": detail}, status=409)
