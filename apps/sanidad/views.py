from datetime import date

from django.db.models import Q
from rest_framework import permissions, viewsets
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from apps.accounts.permissions import IsStaffMember

from . import resumen as calculos
from .models import (
    DocumentoPersonal,
    EquipoFrio,
    Manipulador,
    Mantenimiento,
    Origen,
    RegistroLimpieza,
    RegistroMantenimiento,
    RegistroTemperatura,
    SesionCapacitacion,
    TareaLimpieza,
)
from .serializers import (
    DocumentoPersonalSerializer,
    EquipoFrioSerializer,
    ManipuladorSerializer,
    MantenimientoSerializer,
    RegistroLimpiezaSerializer,
    RegistroMantenimientoSerializer,
    RegistroTemperaturaSerializer,
    SesionCapacitacionSerializer,
    TareaLimpiezaSerializer,
)


class StaffLeeAdminEscribe(permissions.BasePermission):
    """El equipo consulta; solo el admin configura."""

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and getattr(user, "is_staff_member", False)):
            return False
        return request.method in permissions.SAFE_METHODS or user.is_admin


class StaffAnotaAdminCorrige(permissions.BasePermission):
    """El equipo anota y consulta; corregir o borrar un registro es del admin.

    Un registro sanitario es evidencia: quien lo anotó no lo cambia después.
    """

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and getattr(user, "is_staff_member", False)):
            return False
        if request.method in permissions.SAFE_METHODS or request.method == "POST":
            return True
        return user.is_admin


def mes_de(request):
    """'?mes=2026-12' -> (2026, 12); sin parámetro, None."""
    valor = request.query_params.get("mes")
    if not valor:
        return None
    try:
        ano, mes = (int(x) for x in valor.split("-"))
        date(ano, mes, 1)
    except (ValueError, TypeError):
        raise ValidationError({"mes": "Usa el formato AAAA-MM."})
    return ano, mes


class SinPaginar:
    pagination_class = None


class EquipoFrioViewSet(SinPaginar, viewsets.ModelViewSet):
    queryset = EquipoFrio.objects.all()
    serializer_class = EquipoFrioSerializer
    permission_classes = [StaffLeeAdminEscribe]


class RegistroTemperaturaViewSet(SinPaginar, viewsets.ModelViewSet):
    serializer_class = RegistroTemperaturaSerializer
    permission_classes = [StaffAnotaAdminCorrige]

    def get_queryset(self):
        qs = RegistroTemperatura.objects.select_related("equipo", "registrado_por")
        mes = mes_de(self.request)
        if mes:
            qs = qs.filter(registrado_en__year=mes[0], registrado_en__month=mes[1])
        else:
            qs = qs[:200] if self.action == "list" else qs
        equipo = self.request.query_params.get("equipo")
        if equipo and mes:
            qs = qs.filter(equipo_id=equipo)
        return qs

    def perform_create(self, serializer):
        serializer.save(registrado_por=self.request.user, origen=Origen.PANEL)


class TareaLimpiezaViewSet(SinPaginar, viewsets.ModelViewSet):
    queryset = TareaLimpieza.objects.all()
    serializer_class = TareaLimpiezaSerializer
    permission_classes = [StaffLeeAdminEscribe]


class RegistroLimpiezaViewSet(SinPaginar, viewsets.ModelViewSet):
    serializer_class = RegistroLimpiezaSerializer
    permission_classes = [StaffAnotaAdminCorrige]

    def get_queryset(self):
        qs = RegistroLimpieza.objects.select_related("tarea", "hecho_por")
        mes = mes_de(self.request)
        if mes:
            return qs.filter(hecho_en__year=mes[0], hecho_en__month=mes[1])
        return qs[:200] if self.action == "list" else qs

    def perform_create(self, serializer):
        serializer.save(hecho_por=self.request.user, origen=Origen.PANEL)


class ManipuladorViewSet(SinPaginar, viewsets.ModelViewSet):
    queryset = Manipulador.objects.prefetch_related("documentos")
    serializer_class = ManipuladorSerializer
    permission_classes = [StaffLeeAdminEscribe]


class DocumentoPersonalViewSet(SinPaginar, viewsets.ModelViewSet):
    queryset = DocumentoPersonal.objects.select_related("manipulador")
    serializer_class = DocumentoPersonalSerializer
    permission_classes = [StaffLeeAdminEscribe]


class SesionCapacitacionViewSet(SinPaginar, viewsets.ModelViewSet):
    serializer_class = SesionCapacitacionSerializer
    permission_classes = [StaffLeeAdminEscribe]

    def get_queryset(self):
        qs = SesionCapacitacion.objects.prefetch_related("asistentes")
        ano = self.request.query_params.get("ano")
        if ano and ano.isdigit():
            qs = qs.filter(fecha__year=int(ano))
        return qs


class MantenimientoViewSet(SinPaginar, viewsets.ModelViewSet):
    queryset = Mantenimiento.objects.prefetch_related("registros")
    serializer_class = MantenimientoSerializer
    permission_classes = [StaffLeeAdminEscribe]
    http_method_names = ["get", "patch", "head", "options"]


class RegistroMantenimientoViewSet(SinPaginar, viewsets.ModelViewSet):
    queryset = RegistroMantenimiento.objects.select_related("mantenimiento")
    serializer_class = RegistroMantenimientoSerializer
    # Probar la alarma o recibir al fumigador lo hace quien esté en el local
    permission_classes = [StaffAnotaAdminCorrige]

    def perform_create(self, serializer):
        serializer.save(registrado_por=self.request.user)


@api_view(["GET"])
@permission_classes([IsStaffMember])
def resumen(request):
    return Response(calculos.resumen())


@api_view(["GET"])
@permission_classes([IsStaffMember])
def planilla_recepcion(request):
    """Insumos recibidos en el mes, con lo que se revisó al recibirlos."""
    from apps.inventory.models import PurchaseOrderItem

    mes = mes_de(request)
    if not mes:
        raise ValidationError({"mes": "Falta el mes (AAAA-MM)."})
    items = (
        # Un ítem se puede comprar suelto dentro de una orden que sigue
        # pendiente: sin fecha de compra de la orden, cuenta cuándo se tocó.
        PurchaseOrderItem.objects.filter(is_purchased=True)
        .filter(
            Q(purchase_order__purchased_at__year=mes[0], purchase_order__purchased_at__month=mes[1])
            | Q(
                purchase_order__purchased_at__isnull=True,
                updated_at__year=mes[0],
                updated_at__month=mes[1],
            )
        )
        .select_related("raw_material__unit", "purchase_order")
        .order_by("purchase_order__purchased_at", "raw_material__name")
    )
    filas = [
        {
            "item_id": i.id,
            "orden_id": i.purchase_order_id,
            "fecha": i.purchase_order.purchased_at or i.updated_at,
            "insumo": i.raw_material.name,
            "cantidad": i.quantity_purchased,
            "unidad": i.raw_material.unit.abbreviation,
            "proveedor": i.supplier or i.raw_material.supplier,
            "lote": i.lote,
            "fecha_vencimiento": i.fecha_vencimiento,
            "registro_invima": i.registro_invima,
            "temperatura_recepcion": i.temperatura_recepcion,
            "empaque_ok": i.empaque_ok,
            "aceptado": i.aceptado,
            "recibido_por": i.recibido_por,
            "observaciones": i.observaciones_recepcion,
            "revisado": i.recibido_en is not None,
        }
        for i in items
    ]
    return Response(filas)
