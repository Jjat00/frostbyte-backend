"""Temperaturas y limpieza anotadas por WhatsApp (módulo Sanidad).

Quien está en la barra no abre el panel para anotar que la nevera marcó 4 °C:
le escribe a Frosty "nevera 4 grados" o "ya limpié baños y mesas" y queda en
el registro que se imprime para el IDSN. El modelo entiende qué equipo y qué
tarea; el código busca, valida el número y escribe.
"""

import logging
from decimal import Decimal, InvalidOperation

from django.utils import timezone
from langchain_core.tools import tool

from apps.sanidad import resumen as calculos
from apps.sanidad.models import (
    INICIO_JORNADA,
    EquipoFrio,
    Origen,
    RegistroLimpieza,
    RegistroTemperatura,
    TareaLimpieza,
)
from apps.search import matches_search, normalize_text

logger = logging.getLogger(__name__)

MUTATING = {"anotar_temperatura", "anotar_limpieza"}

# Más allá de esto casi seguro es un error de dedo o de unidades.
TEMP_MIN, TEMP_MAX = Decimal("-40"), Decimal("30")

# Entre las 6 a. m. y esta hora (Colombia) un registro sin momento es "al
# abrir"; después, y hasta las 6 a. m. del día siguiente, "al cerrar".
HORA_CORTE = 15

# Hasta cuándo quien anotó una lectura fuera de rango completa qué hizo.
VENTANA_ACCION = timezone.timedelta(hours=2)

PROMPT = """

SANIDAD (registros que pide el IDSN): anotas temperaturas y limpieza.
- "nevera 4", "el congelador está en -18", una foto del termómetro: anotar_temperatura. \
Si hay un solo equipo, no preguntes cuál. Si te da varias, una llamada por equipo. El \
momento (al abrir o al cerrar) lo deduces de lo que dice; si no lo dice, déjalo vacío.
- Si la tool dice que está FUERA DE RANGO, pregúntale qué hizo (ajustar el termostato, \
mover productos, botar algo) y vuelve a llamar anotar_temperatura con la misma \
temperatura y accion_correctiva: eso completa la lectura que acaba de anotar esa misma \
persona, no anota otra. Corregir lo que anotó otro se hace desde el panel.
- "ya limpié baños y mesas": anotar_limpieza con las tareas como las dijo; la tool las \
busca. Si alguna no aparece, dile cuáles hay.
- "qué falta", "qué me toca": pendientes_sanidad. Repite lo que devuelve, corto.
- Lo demás de Sanidad (certificados, capacitaciones, mantenimientos) se cambia desde la web."""


def build_prompt():
    return PROMPT


def _quien(contact):
    return (contact.customer_name or contact.profile_name or contact.phone or "").strip()[:120]


def _buscar_equipo(texto):
    activos = list(EquipoFrio.objects.filter(activo=True))
    if not texto.strip():
        return activos
    exactos = [e for e in activos if normalize_text(e.nombre) == normalize_text(texto)]
    if exactos:
        return exactos
    encontrados = [e for e in activos if matches_search(texto, e.nombre)]
    if not encontrados:
        # "congelador" contra un equipo llamado "Freezer": por tipo
        encontrados = [e for e in activos if normalize_text(e.tipo) in normalize_text(texto)]
    return encontrados


def _buscar_tarea(texto):
    activas = list(TareaLimpieza.objects.filter(activa=True))
    return [t for t in activas if matches_search(texto, f"{t.area} {t.nombre}")]


def build_sanitary_tools(contact):
    @tool
    def anotar_temperatura(
        temperatura: float, equipo: str = "", momento: str = "", accion_correctiva: str = ""
    ) -> str:
        """Anota la temperatura de una nevera o congelador.

        temperatura: en °C (negativa en el congelador). equipo: el nombre como
        lo dijo ("nevera", "congelador del piso 3"); vacío si solo hay uno.
        momento: "apertura", "cierre" o vacío. accion_correctiva: qué se hizo si
        estaba fuera de rango (completa la lectura que esta misma persona
        anotó en las últimas 2 horas en vez de anotar otra).
        """
        try:
            valor = Decimal(str(temperatura)).quantize(Decimal("0.1"))
        except (InvalidOperation, ValueError):
            return "No entendí la temperatura. Pídela en grados, por ejemplo 4 o -18."
        if not TEMP_MIN <= valor <= TEMP_MAX:
            return f"{valor} °C no parece una lectura real. Confírmala antes de anotarla."
        equipos = _buscar_equipo(equipo)
        if not equipos:
            nombres = ", ".join(EquipoFrio.objects.filter(activo=True).values_list("nombre", flat=True))
            return f"No encontré ese equipo. Los que hay: {nombres or 'ninguno (se crean en el panel)'}."
        if len(equipos) > 1:
            return "¿Cuál de estos? " + ", ".join(e.nombre for e in equipos)
        equipo_obj = equipos[0]

        ahora = timezone.now()
        if accion_correctiva.strip():
            reciente = (
                # Solo la lectura que esta misma persona acaba de anotar por
                # WhatsApp: completarla es parte de la misma anotación.
                # Corregir lo que anotó otro es del admin, desde el panel.
                RegistroTemperatura.objects.filter(
                    equipo=equipo_obj, temperatura=valor, fuera_de_rango=True, accion_correctiva="",
                    contacto=contact, origen=Origen.WHATSAPP,
                    registrado_en__gte=ahora - VENTANA_ACCION,
                )
                .order_by("-registrado_en")
                .first()
            )
            if reciente:
                reciente.accion_correctiva = accion_correctiva.strip()
                reciente.save(update_fields=["accion_correctiva"])
                return f"Listo: quedó anotado qué se hizo con {equipo_obj.nombre} ({valor} °C)."

        momento = momento.strip().lower()
        if momento not in RegistroTemperatura.Momento.values:
            momento = (
                RegistroTemperatura.Momento.APERTURA
                if INICIO_JORNADA <= timezone.localtime(ahora).hour < HORA_CORTE
                else RegistroTemperatura.Momento.CIERRE
            )
        registro = RegistroTemperatura.objects.create(
            equipo=equipo_obj,
            temperatura=valor,
            momento=momento,
            accion_correctiva=accion_correctiva.strip(),
            registrado_por_nombre=_quien(contact),
            contacto=contact,
            origen=Origen.WHATSAPP,
        )
        texto = f"Anotado: {equipo_obj.nombre}, {valor} °C ({registro.get_momento_display().lower()})."
        if registro.fuera_de_rango and not registro.accion_correctiva:
            texto += (
                f" FUERA DE RANGO: debe estar entre {equipo_obj.temp_min} y {equipo_obj.temp_max} °C."
                " Pregunta qué se hizo."
            )
        return texto

    @tool
    def anotar_limpieza(tareas: list[str], observaciones: str = "") -> str:
        """Anota tareas de limpieza hechas ahora. tareas: como las dijo
        ("baños", "mesas", "máquina de hielo")."""
        hechas, sin_encontrar, dudas = [], [], []
        for texto in tareas:
            encontradas = _buscar_tarea(texto)
            if not encontradas:
                sin_encontrar.append(texto)
            elif len(encontradas) > 1:
                # "nevera" es el interior Y el depósito de agua: anotar las dos
                # sería dejar evidencia de algo que no se hizo
                opciones = " o ".join(f"{t.area}: {t.nombre}" for t in encontradas)
                dudas.append(f"{texto} ({opciones})")
            else:
                for tarea in encontradas:
                    RegistroLimpieza.objects.create(
                        tarea=tarea,
                        observaciones=observaciones.strip(),
                        hecho_por_nombre=_quien(contact),
                        origen=Origen.WHATSAPP,
                    )
                    hechas.append(f"{tarea.area}: {tarea.nombre}")
        partes = []
        if hechas:
            partes.append("Anotado: " + "; ".join(hechas) + ".")
        if dudas:
            partes.append("Pregunta cuál: " + "; ".join(dudas) + ".")
        if sin_encontrar:
            disponibles = "; ".join(
                f"{t.area}: {t.nombre}" for t in TareaLimpieza.objects.filter(activa=True)
            )
            partes.append(f"No encontré: {', '.join(sin_encontrar)}. Las tareas son: {disponibles}.")
        return " ".join(partes) or "No me dijo ninguna tarea."

    @tool
    def pendientes_sanidad() -> str:
        """Lo que falta hoy en Sanidad: temperaturas y limpieza pendientes,
        más avisos de vencimientos."""
        lineas = []
        for fila in calculos.temperaturas_de_hoy():
            faltan = [m for m, hecho in (("al abrir", fila["apertura"]), ("al cerrar", fila["cierre"])) if not hecho]
            if faltan:
                lineas.append(f"- Temperatura de {fila['equipo']}: falta {' y '.join(faltan)}")
        for r in calculos.fuera_de_rango_sin_accion():
            lineas.append(f"- {r['equipo']} marcó {r['temperatura']} °C y no dice qué se hizo")
        for t in calculos.limpieza_pendiente():
            lineas.append(f"- Limpieza ({t['frecuencia'].lower()}): {t['area']}, {t['nombre']}")
        for a in calculos.personal():
            estado = {"falta": "falta", "vencido": "vencido", "por_vencer": "por vencer"}[a["estado"]]
            lineas.append(f"- {a['manipulador']}: {a['documento'].lower()} {estado}")
        for m in calculos.mantenimientos():
            if m["estado"] in ("vencido", "sin_registro"):
                lineas.append(f"- {m['nombre']}: {'vencido' if m['estado'] == 'vencido' else 'sin registro'}")
        for i in calculos.insumos_por_vencer():
            lineas.append(f"- {i['insumo']} vence el {i['fecha_vencimiento']:%d-%m}")
        return "\n".join(lineas) if lineas else "Todo al día en Sanidad."

    return [anotar_temperatura, anotar_limpieza, pendientes_sanidad]
