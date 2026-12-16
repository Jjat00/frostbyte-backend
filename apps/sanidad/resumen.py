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
    inicio_jornada,
    jornada_de,
)

HORAS_CAPACITACION_AL_ANO = Decimal("10")
AVISAR_DIAS_ANTES = 30
VENCIMIENTO_INSUMOS_DIAS = 15


def _inicio(fecha):
    return inicio_jornada(fecha)


def temperaturas_de_hoy(ahora=None):
    """Por equipo activo: si ya se anotó al abrir y al cerrar hoy."""
    ahora = ahora or timezone.now()
    desde = _inicio(jornada_de(ahora))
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


# Hasta cuántas jornadas atrás se muestran los huecos.
DIAS_ATRASO = 7


def _jornadas_abiertas(desde, hasta):
    """Jornadas en que el local estuvo abierto según el panel (abrir y cerrar).

    Sin ese registro no se afirma que hubo atraso: un día sin aperturas
    anotadas no cuenta. Una apertura sin cierre deja abiertas las jornadas
    siguientes hasta que se cierre (o hasta `hasta`).
    """
    from apps.orders.models import StoreStatusEvent

    inicio, fin = _inicio(desde), _inicio(hasta + timedelta(days=1))
    previo = StoreStatusEvent.objects.filter(created_at__lt=inicio).order_by("-created_at").first()
    eventos = list(
        StoreStatusEvent.objects.filter(created_at__gte=inicio, created_at__lt=fin).order_by("created_at")
    )
    dias = set()
    abierto_desde = inicio if previo is not None and previo.is_open else None
    for evento in eventos:
        if evento.is_open and abierto_desde is None:
            abierto_desde = evento.created_at
        elif not evento.is_open and abierto_desde is not None:
            # [apertura, cierre): cerrar a las 6:00 en punto no abre la jornada nueva
            dias.update(_jornadas_entre(abierto_desde, evento.created_at - timedelta(microseconds=1)))
            abierto_desde = None
    if abierto_desde is not None:
        dias.update(_jornadas_entre(abierto_desde, fin - timedelta(seconds=1)))
    return {d for d in dias if desde <= d <= hasta}


def _jornadas_entre(desde, hasta):
    dia, ultimo = jornada_de(desde), jornada_de(hasta)
    while dia <= ultimo:
        yield dia
        dia += timedelta(days=1)


def atrasos(ahora=None):
    """Lo que quedó sin anotar en las últimas jornadas, ya cerradas.

    Temperaturas: por jornada y equipo, los momentos que faltaron. Limpieza:
    las tareas que no se hicieron en su periodo anterior (ayer para las
    diarias, la semana pasada para las semanales...). Solo cuenta desde que
    existe el equipo o la tarea, y solo las jornadas en que el local abrió.
    """
    ahora = ahora or timezone.now()
    hoy = jornada_de(ahora)
    primera = hoy - timedelta(days=DIAS_ATRASO)
    # Hasta dos meses atrás: el periodo anterior de una tarea mensual empieza
    # antes de los 7 días que se muestran de temperaturas y diarias.
    abiertas = _jornadas_abiertas(hoy - timedelta(days=62), hoy - timedelta(days=1))

    def abrio(dia):
        return dia in abiertas

    def abrio_entre(desde, hasta):
        return any(desde <= d <= hasta for d in abiertas)

    temperaturas = []
    for equipo in EquipoFrio.objects.filter(activo=True):
        desde = max(primera, jornada_de(equipo.created_at) + timedelta(days=1))
        regs = equipo.registros.filter(registrado_en__gte=_inicio(desde), registrado_en__lt=_inicio(hoy))
        hechos = {}
        for r in regs:
            hechos.setdefault(jornada_de(r.registrado_en), set()).add(r.momento)
        dia = desde
        while dia < hoy:
            if abrio(dia):
                momentos = hechos.get(dia, set())
                faltan = [
                    m for m in (RegistroTemperatura.Momento.APERTURA, RegistroTemperatura.Momento.CIERRE)
                    if m not in momentos
                ]
                if faltan:
                    temperaturas.append(
                        {"jornada": dia, "equipo_id": equipo.id, "equipo": equipo.nombre, "faltan": faltan}
                    )
            dia += timedelta(days=1)

    limpieza = []
    for tarea in TareaLimpieza.objects.filter(activa=True):
        creada = jornada_de(tarea.created_at)
        if tarea.frecuencia == "diaria":
            periodos = [(d, d) for d in (hoy - timedelta(days=n) for n in range(DIAS_ATRASO, 0, -1))]
        else:
            inicio_actual = inicio_del_periodo(tarea.frecuencia, _inicio(hoy))
            inicio_anterior = inicio_del_periodo(tarea.frecuencia, _inicio(inicio_actual - timedelta(days=1)))
            periodos = [(inicio_anterior, inicio_actual - timedelta(days=1))]
        for desde, hasta in periodos:
            # Un periodo que empezó antes de crear la tarea no se le cobra
            if desde <= creada:
                continue
            if not abrio_entre(desde, hasta):
                continue
            hecha = tarea.registros.filter(
                hecho_en__gte=_inicio(desde), hecho_en__lt=_inicio(hasta + timedelta(days=1))
            ).exists()
            if not hecha:
                limpieza.append({
                    "tarea_id": tarea.id,
                    "area": tarea.area,
                    "nombre": tarea.nombre,
                    "frecuencia": tarea.frecuencia,
                    "desde": desde,
                    "hasta": hasta,
                })
    temperaturas.sort(key=lambda f: (f["jornada"], f["equipo"]), reverse=True)
    limpieza.sort(key=lambda f: (f["hasta"], f["area"], f["nombre"]), reverse=True)
    return {"temperaturas": temperaturas, "limpieza": limpieza, "sin_registro_de_aperturas": not abiertas}


def resumen(ahora=None):
    return {
        "jornada": jornada_de(ahora),
        "temperaturas_hoy": temperaturas_de_hoy(ahora),
        "atrasos": atrasos(ahora),
        "fuera_de_rango_sin_accion": fuera_de_rango_sin_accion(ahora),
        "limpieza_pendiente": limpieza_pendiente(ahora),
        "personal": personal(ahora),
        "mantenimientos": mantenimientos(ahora),
        "capacitacion": capacitacion(ahora),
        "insumos_por_vencer": insumos_por_vencer(ahora),
    }
