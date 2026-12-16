from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

# Margen por relojes desfasados entre el celular y el servidor.
TOLERANCIA_RELOJ = timedelta(minutes=5)


def no_en_el_futuro(valor):
    """Un registro de algo que ya se hizo no puede tener fecha futura."""
    if hasattr(valor, "hour"):
        if valor > timezone.now() + TOLERANCIA_RELOJ:
            raise serializers.ValidationError("No puede ser una fecha futura.")
    elif valor > timezone.localdate():
        raise serializers.ValidationError("No puede ser una fecha futura.")
    return valor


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


def _nombre(user):
    if user is None:
        return ""
    return user.get_full_name() or user.username


class EquipoFrioSerializer(serializers.ModelSerializer):
    tipo_display = serializers.CharField(source="get_tipo_display", read_only=True)

    class Meta:
        model = EquipoFrio
        fields = ["id", "nombre", "tipo", "tipo_display", "piso", "temp_min", "temp_max", "activo"]


class RegistroTemperaturaSerializer(serializers.ModelSerializer):
    equipo_nombre = serializers.CharField(source="equipo.nombre", read_only=True)
    momento_display = serializers.CharField(source="get_momento_display", read_only=True)
    quien = serializers.SerializerMethodField()

    class Meta:
        model = RegistroTemperatura
        fields = [
            "id", "equipo", "equipo_nombre", "temperatura", "momento", "momento_display",
            "fuera_de_rango", "accion_correctiva", "quien", "origen", "registrado_en",
        ]
        read_only_fields = ["fuera_de_rango", "origen"]
        extra_kwargs = {"registrado_en": {"validators": [no_en_el_futuro]}}

    def get_quien(self, obj):
        return obj.registrado_por_nombre or _nombre(obj.registrado_por)


class TareaLimpiezaSerializer(serializers.ModelSerializer):
    frecuencia_display = serializers.CharField(source="get_frecuencia_display", read_only=True)

    class Meta:
        model = TareaLimpieza
        fields = [
            "id", "area", "nombre", "procedimiento", "producto", "concentracion",
            "frecuencia", "frecuencia_display", "orden", "activa",
        ]


class RegistroLimpiezaSerializer(serializers.ModelSerializer):
    tarea_nombre = serializers.CharField(source="tarea.nombre", read_only=True)
    area = serializers.CharField(source="tarea.area", read_only=True)
    quien = serializers.SerializerMethodField()

    class Meta:
        model = RegistroLimpieza
        fields = ["id", "tarea", "tarea_nombre", "area", "observaciones", "quien", "origen", "hecho_en", "anotado_en"]
        read_only_fields = ["origen", "anotado_en"]
        extra_kwargs = {"hecho_en": {"validators": [no_en_el_futuro]}}

    def get_quien(self, obj):
        return obj.hecho_por_nombre or _nombre(obj.hecho_por)


class DocumentoPersonalSerializer(serializers.ModelSerializer):
    tipo_display = serializers.CharField(source="get_tipo_display", read_only=True)
    manipulador_nombre = serializers.CharField(source="manipulador.nombre", read_only=True)

    class Meta:
        model = DocumentoPersonal
        fields = [
            "id", "manipulador", "manipulador_nombre", "tipo", "tipo_display", "fecha",
            "vence", "entidad", "detalle", "created_at",
        ]


class ManipuladorSerializer(serializers.ModelSerializer):
    documentos = DocumentoPersonalSerializer(many=True, read_only=True)

    class Meta:
        model = Manipulador
        fields = ["id", "nombre", "cedula", "cargo", "usuario", "activo", "documentos"]


class SesionCapacitacionSerializer(serializers.ModelSerializer):
    asistentes_nombres = serializers.SerializerMethodField()

    class Meta:
        model = SesionCapacitacion
        fields = [
            "id", "tema", "fecha", "duracion_horas", "dictada_por", "evaluacion",
            "asistentes", "asistentes_nombres",
        ]
        extra_kwargs = {"fecha": {"validators": [no_en_el_futuro]}}

    def validate_duracion_horas(self, valor):
        if valor is None or valor <= 0:
            raise serializers.ValidationError("La duración tiene que ser mayor que cero.")
        return valor

    def get_asistentes_nombres(self, obj):
        return [m.nombre for m in obj.asistentes.all()]


class RegistroMantenimientoSerializer(serializers.ModelSerializer):
    mantenimiento_nombre = serializers.CharField(source="mantenimiento.nombre", read_only=True)

    class Meta:
        model = RegistroMantenimiento
        fields = ["id", "mantenimiento", "mantenimiento_nombre", "fecha", "realizado_por", "detalle", "created_at"]
        extra_kwargs = {"fecha": {"validators": [no_en_el_futuro]}}


class MantenimientoSerializer(serializers.ModelSerializer):
    ultimo = serializers.SerializerMethodField()
    proxima_fecha = serializers.SerializerMethodField()

    class Meta:
        model = Mantenimiento
        fields = ["id", "clave", "nombre", "frecuencia_dias", "descripcion", "activo", "ultimo", "proxima_fecha"]
        read_only_fields = ["clave"]

    def get_ultimo(self, obj):
        ultimo = obj.ultimo()
        return RegistroMantenimientoSerializer(ultimo).data if ultimo else None

    def get_proxima_fecha(self, obj):
        return obj.proxima_fecha()
