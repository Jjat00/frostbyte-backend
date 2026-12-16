"""Qué falta hoy: lo que el panel y Frosty le recuerdan al equipo.

Un solo lugar calcula los pendientes para que el panel y WhatsApp digan lo
mismo. Todo en hora de Colombia (settings.TIME_ZONE).
"""

from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from .models import (
    DocumentoPersonal,
    EquipoFrio,
    Manipulador,
    Mantenimiento,
    RegistroLimpieza,
    RegistroTemperatura,
    SesionCapacitacion,
    TareaLimpieza,
    inicio_del_periodo,
)

HORAS_CAPACITACION_AL_ANO = Decimal("10")
AVISAR_DIAS_ANTES = 30
VENCIMIENTO_INSUMOS_DIAS = 15


def _inicio(fecha):
    return timezone.make_aware(datetime.combine(fecha, time.min))


def temperaturas_de_hoy(ahora=None):
    """Por equipo activo: si ya se anotó al abrir y al cerrar hoy."""
    ahora = ahora or timezone.now()
    desde = _inicio(timezone.localdate(ahora))
    filas = []
    for equipo in EquipoFrio.objects.filter(activo=True):
        registros = list(
            equipo.registros.filter(registrado_en__gte=desde, registrado_en__lte=ahora).order_by("registrado_en")
        )
        momentos = {r.momento for r in registros}
        filas.append({
            "equipo_id": equipo.id,
            "equipo": equipo.nombre,
            "apertura": RegistroTemperatura.Momento.APERTURA in momentos,
            "cierre": RegistroTemperatura.Momento.CIERRE in momentos,
            "ultima": float(registros[-1].temperatura) if registros else None,
        })
    return filas


def limpieza_pendiente(ahora=None):
    """Tareas activas que no se han hecho en su periodo (hoy, esta semana...)."""
    ahora = ahora or timezone.now()
    pendientes = []
    for tarea in TareaLimpieza.objects.filter(activa=True):
        desde = _inicio(inicio_del_periodo(tarea.frecuencia, ahora))
        if not tarea.registros.filter(hecho_en__gte=desde, hecho_en__lte=ahora).exists():
            pendientes.append({
                "id": tarea.id,
                "area": tarea.area,
                "nombre": tarea.nombre,
                "frecuencia": tarea.get_frecuencia_display(),
            })
    return pendientes


def personal(ahora=None):
    """Por manipulador activo: qué documento falta, venció o está por vencer."""
    hoy = timezone.localdate(ahora or timezone.now())
    alertas = []
    for persona in Manipulador.objects.filter(activo=True):
        for tipo, etiqueta in DocumentoPersonal.Tipo.choices:
            ultimo = persona.documentos.filter(tipo=tipo).order_by("-fecha").first()
            if ultimo is None:
                estado = "falta"
            elif ultimo.vence and ultimo.vence < hoy:
                estado = "vencido"
            elif ultimo.vence and ultimo.vence <= hoy + timedelta(days=AVISAR_DIAS_ANTES):
                estado = "por_vencer"
            else:
                continue
            alertas.append({
                "manipulador_id": persona.id,
                "manipulador": persona.nombre,
                "tipo": tipo,
                "documento": etiqueta,
                "estado": estado,
                "vence": ultimo.vence if ultimo else None,
            })
    return alertas


def mantenimientos(ahora=None):
    hoy = timezone.localdate(ahora or timezone.now())
    filas = []
    for m in Mantenimiento.objects.filter(activo=True):
        proxima = m.proxima_fecha()
        if proxima is None:
            estado = "sin_registro"
        elif proxima < hoy:
            estado = "vencido"
        elif proxima <= hoy + timedelta(days=min(AVISAR_DIAS_ANTES, m.frecuencia_dias // 3 or 1)):
            estado = "proximo"
        else:
            estado = "al_dia"
        filas.append({"id": m.id, "nombre": m.nombre, "proxima_fecha": proxima, "estado": estado})
    return filas


def capacitacion(ahora=None):
    ano = timezone.localdate(ahora or timezone.now()).year
    horas = (
        SesionCapacitacion.objects.filter(fecha__year=ano).aggregate(t=Sum("duracion_horas"))["t"]
        or Decimal("0")
    )
    return {"ano": ano, "horas": float(horas), "meta": float(HORAS_CAPACITACION_AL_ANO)}


def insumos_por_vencer(ahora=None):
    """Insumos recibidos con fecha de vencimiento en los próximos días (o ya vencida).

    Solo mira compras de los últimos 120 días: lo de antes ya se gastó.
    """
    from apps.inventory.models import PurchaseOrderItem

    ahora = ahora or timezone.now()
    hoy = timezone.localdate(ahora)
    items = (
        PurchaseOrderItem.objects.filter(
            fecha_vencimiento__isnull=False,
            fecha_vencimiento__lte=hoy + timedelta(days=VENCIMIENTO_INSUMOS_DIAS),
            created_at__gte=ahora - timedelta(days=120),
        )
        .exclude(aceptado=False)
        .select_related("raw_material")
        .order_by("fecha_vencimiento")
    )
    return [
        {
            "item_id": i.id,
            "insumo": i.raw_material.name,
            "lote": i.lote,
            "fecha_vencimiento": i.fecha_vencimiento,
            "vencido": i.fecha_vencimiento < hoy,
        }
        for i in items
    ]


def fuera_de_rango_sin_accion(ahora=None):
    ahora = ahora or timezone.now()
    regs = RegistroTemperatura.objects.filter(
        fuera_de_rango=True, accion_correctiva="", registrado_en__gte=ahora - timedelta(days=7)
    ).select_related("equipo")
    return [
        {"id": r.id, "equipo": r.equipo.nombre, "temperatura": float(r.temperatura), "registrado_en": r.registrado_en}
        for r in regs
    ]


def resumen(ahora=None):
    return {
        "temperaturas_hoy": temperaturas_de_hoy(ahora),
        "fuera_de_rango_sin_accion": fuera_de_rango_sin_accion(ahora),
        "limpieza_pendiente": limpieza_pendiente(ahora),
        "personal": personal(ahora),
        "mantenimientos": mantenimientos(ahora),
        "capacitacion": capacitacion(ahora),
        "insumos_por_vencer": insumos_por_vencer(ahora),
    }
