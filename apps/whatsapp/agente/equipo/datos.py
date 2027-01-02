"""Consultas libres: para la pregunta que ninguna ruta del panel contesta.

Las rutas de la web responden lo que tiene pantalla. "¿Quién es el cliente que
más pide?", "¿cuántos lulos se vendieron el 24 de diciembre?" o "¿qué día
cerramos más tarde?" no la tienen, y una ruta nueva por cada pregunta no acaba
nunca. Aquí el modelo arma la consulta con piezas (tabla, filtros, grupos,
medidas) y el código la corre con el ORM.

No es SQL a propósito: con piezas no hay cómo escribir, ni llamar funciones de
la base, ni salirse de TABLAS. De cada tabla se abre solo lo que está escrito
ahí: contraseñas, llaves, correos, cédulas y los números autorizados no están.
"""

import json
import logging
from datetime import datetime

from django.apps import apps
from django.core.exceptions import FieldError, ValidationError
from django.db import DatabaseError, connection, transaction
from django.db.models import Avg, Count, F, Max, Min, Sum
from django.utils import timezone
from langchain_core.tools import tool

from apps.search import normalize_text

logger = logging.getLogger(__name__)

LIMITE = 100
LARGO_RESPUESTA = 8000
ESPERA_MS = 8000

# {tabla: (modelo, campos abiertos, nota para el modelo)}. Un campo que apunta
# a otra tabla solo se puede seguir si esa tabla también está aquí.
TABLAS = {
    "ventas": (
        "orders.OrderItem",
        "order product_variant quantity unit_price subtotal notes is_paid payment_method paid_at "
        "is_delivered delivered_at created_at",
        "una línea por producto de cada pedido; plata vendida = sum:subtotal con is_paid true, sin "
        "los cancelados y por order__created_at (no resta descuentos)",
    ),
    "pedidos": (
        "orders.Order",
        "items order_number order_type source customer_name customer_phone customer_notes table "
        "table_number table_floor delivery_address delivery_fee status payment_method is_paid "
        "subtotal discount total created_at completed_at",
        "un pedido; para plata o cantidades de productos usa ventas",
    ),
    "mesas": ("orders.Table", "table_number floor table_name visit_count is_active", ""),
    "aperturas": ("orders.StoreStatusEvent", "is_open created_at", "cada vez que se abrió o cerró"),
    "productos": (
        "products.Product",
        "variants category business name description history is_active is_coming_soon created_at "
        "updated_at",
        "",
    ),
    "tamanos": ("products.ProductVariant", "product name price is_active recipe_items", ""),
    "categorias": ("products.Category", "business name description is_active", ""),
    "negocios": ("business.Business", "name slug", ""),
    "insumos": (
        "inventory.RawMaterial",
        "business name unit current_stock minimum_stock cost_per_unit supplier is_active updated_at",
        "",
    ),
    "unidades": ("inventory.UnitOfMeasure", "name abbreviation", ""),
    "recetas": (
        "inventory.Recipe",
        "product_variant raw_material quantity notes",
        "cuánto insumo gasta cada tamaño",
    ),
    "compras": (
        "inventory.PurchaseOrder",
        "items order_number business status notes estimated_total actual_total purchased_at created_at",
        "órdenes de compra",
    ),
    "compras_detalle": (
        "inventory.PurchaseOrderItem",
        "purchase_order raw_material quantity_needed quantity_purchased estimated_unit_price "
        "actual_unit_price supplier is_purchased comprado_en fecha_vencimiento lote",
        "a cuánto y a quién se compró cada insumo",
    ),
    "gastos": (
        "expenses.OperationalExpense",
        "business category kind description amount expense_date status payment_method paid_at notes "
        "created_at",
        "sin contar los cancelled; las compras de insumos van en compras",
    ),
    "gastos_categorias": ("expenses.ExpenseCategory", "name kind", ""),
    "gastos_fijos": (
        "expenses.RecurringExpenseTemplate",
        "name business category amount recurrence_type day_of_month day_of_week is_active next_due_date",
        "",
    ),
    "opiniones": (
        "feedback.Feedback",
        "customer_name comment rating feedback_type status created_at",
        "",
    ),
    "reservas": (
        "reservations.Reservation",
        "reservation_type status customer_name customer_phone party_size floor date start_time "
        "end_time vip_slot deposit_amount table notes created_at",
        "",
    ),
    "canciones": (
        "music.SongRequest",
        "floor song_name artist_name status created_at played_at",
        "lo que se ha pedido para sonar",
    ),
    "videos": ("youtube.VideoRequest", "title channel_name status created_at played_at", ""),
    "juegos": (
        "games.GameRoom",
        "game_type status total_rounds created_at finished_at",
        "salas de juego",
    ),
    "clientes_whatsapp": (
        "whatsapp.WhatsAppContact",
        "customer_name profile_name phone default_address notes human_handoff is_blocked "
        "last_message_at created_at",
        "",
    ),
    "mensajes_whatsapp": (
        "whatsapp.ChatMessage",
        "phone direction author body created_at",
        "los chats con los clientes",
    ),
    "temperaturas": (
        "sanidad.RegistroTemperatura",
        "equipo temperatura momento fuera_de_rango accion_correctiva registrado_por_nombre "
        "registrado_en",
        "",
    ),
    "neveras": ("sanidad.EquipoFrio", "nombre tipo piso temp_min temp_max activo", ""),
    "limpiezas": (
        "sanidad.RegistroLimpieza", "tarea observaciones hecho_por_nombre hecho_en", "",
    ),
    "limpiezas_tareas": ("sanidad.TareaLimpieza", "area nombre frecuencia activa", ""),
    "turnos": ("avisos.Shift", "user started_at ended_at", "turnos del personal"),
    "atencion_mesas": (
        "avisos.TableCall", "table created_at taken_by taken_at closed_at", "mesas que llamaron",
    ),
    "personal": (
        "accounts.User",
        "username first_name last_name role is_active",
        "cuentas; las de role customer son clientes que entraron con Google",
    ),
}

# Lo escribe gente de afuera: leerlo obliga a confirmar cualquier cambio del
# mismo mensaje (ver panel.DE_TERCEROS)
DE_TERCEROS = {"body", "comment", "customer_notes", "notes", "customer_name", "profile_name"}

PARTES_DE_FECHA = {"date", "year", "month", "day", "week", "iso_week_day", "hour", "time"}
COMPARAR = {
    "exact", "iexact", "contains", "icontains", "startswith", "istartswith", "gt", "gte", "lt",
    "lte", "in", "range", "isnull",
}
TEXTO = {"contains": "contains", "icontains": "contains", "iexact": "exact",
         "startswith": "startswith", "istartswith": "startswith"}
MEDIDAS = {"sum": Sum, "avg": Avg, "min": Min, "max": Max}

PROMPT = """

CUALQUIER OTRA PREGUNTA: lo que no tenga una ruta arriba lo averiguas con consultar_datos, que lee \
casi todo el negocio. Antes de decir "no sé" o "no puedo ver eso", inténtalo. Las cifras de ventas \
y ganancias que sí tienen ruta, por la ruta.
Tablas (un campo con -> sigue a otra tabla con doble guion bajo: order__table__floor):
{tablas}
- Fechas en hora de Colombia, con partes: created_at__date, __year, __month, __hour, __iso_week_day \
(1 es lunes). La jornada pasa de medianoche.
- Textos: con __contains, que no mira tildes ni mayúsculas.
- Si salió vacío, revisa el filtro antes de decir que no hay. Si de verdad no está guardado en \
ninguna parte, dile qué dato falta; no lo supongas."""


class Invalida(Exception):
    """La consulta pide algo que no existe o no se abre; el texto es para el modelo."""


def _abiertos():
    return {apps.get_model(m): (n, set(c.split())) for n, (m, c, _) in TABLAS.items()}


def _leer_camino(modelo, camino, partes_finales=frozenset()):
    """(campo final, partes sobrantes, si pasa por un "muchos") de un camino
    ya comprobado contra TABLAS. Invalida si algo no está abierto."""
    abiertos = _abiertos()
    partes = str(camino).split("__")
    campo, muchos = None, False
    while partes:
        nombre = partes[0]
        if modelo is None:
            break
        tabla, campos = abiertos[modelo]
        if nombre == "id" or nombre in campos:
            campo = modelo._meta.get_field(nombre)
            partes.pop(0)
        elif campo is not None and nombre in partes_finales:
            break
        else:
            raise Invalida(
                f"'{nombre}' no está en {tabla}. Tiene: id, {', '.join(sorted(campos))}."
            )
        modelo = None
        if campo.is_relation:
            muchos = muchos or campo.one_to_many or campo.many_to_many
            modelo = campo.related_model
            if modelo not in abiertos:
                raise Invalida(f"'{nombre}' no se puede seguir.")
    sobran = [p for p in partes if p not in partes_finales]
    if sobran:
        raise Invalida(f"No entiendo '{sobran[0]}' en '{camino}'.")
    return campo, partes, muchos


def _es_texto(campo):
    return campo.get_internal_type() in {"CharField", "TextField", "SlugField"}


def _momento(valor, comparacion):
    """Una fecha escrita como fecha y hora de Colombia. "Hasta el 24" incluye
    el 24 completo: sin esto, lte cortaría a las 12 de la noche anterior y
    faltaría justo el día por el que preguntan."""
    try:
        momento = datetime.fromisoformat(str(valor))
    except ValueError:
        raise Invalida(f"'{valor}' no es una fecha: usa AAAA-MM-DD.") from None
    if len(str(valor)) == 10 and comparacion in {"lte", "gt"}:
        momento = momento.replace(hour=23, minute=59, second=59, microsecond=999999)
    return momento if momento.tzinfo else timezone.make_aware(momento)


def _filtros(modelo, filtros):
    """Los filtros listos para el ORM, y si alguno pasa por un "muchos"."""
    salida, muchos = {}, False
    for camino, valor in (filtros or {}).items():
        campo, partes, varios = _leer_camino(modelo, camino, PARTES_DE_FECHA | COMPARAR)
        muchos = muchos or varios
        if partes and partes[-1] in TEXTO and _es_texto(campo):
            base = camino.rsplit("__", 1)[0]
            salida[f"{base}__plain__{TEXTO[partes[-1]]}"] = normalize_text(valor)
            continue
        if (
            campo.get_internal_type() == "DateTimeField"
            and not set(partes) & PARTES_DE_FECHA
            and "isnull" not in partes
        ):
            comparacion = partes[-1] if partes else "exact"
            if comparacion == "range" and isinstance(valor, list) and len(valor) == 2:
                valor = [_momento(valor[0], "gte"), _momento(valor[1], "lte")]
            else:
                valor = _momento(valor, comparacion)
        salida[camino] = valor
    return salida, muchos


def _grupo(modelo, camino):
    _, _, muchos = _leer_camino(modelo, camino, PARTES_DE_FECHA)
    return camino, muchos


def _medida(modelo, texto):
    """'sum:quantity' -> (alias, expresión, si pasa por un "muchos")."""
    operacion, _, camino = str(texto).partition(":")
    if operacion == "count" and not camino:
        return "count", Count("pk"), False
    if operacion not in MEDIDAS and operacion != "count_distinct" or not camino:
        raise Invalida(
            f"'{texto}' no es una medida. Son: count, count_distinct:campo, sum:campo, avg:campo, "
            "min:campo, max:campo."
        )
    _, _, muchos = _leer_camino(modelo, camino)
    alias = f"{operacion}_{camino}"
    if operacion == "count_distinct":
        return alias, Count(camino, distinct=True), muchos
    return alias, MEDIDAS[operacion](camino), muchos


def _valor(valor):
    if isinstance(valor, datetime):
        return timezone.localtime(valor).strftime("%Y-%m-%d %H:%M") if valor.tzinfo else str(valor)
    if isinstance(valor, str):
        return valor[:500]
    if valor is None or isinstance(valor, (bool, int)):
        return valor
    if hasattr(valor, "quantize") or isinstance(valor, float):
        redondo = round(float(valor), 2)
        return int(redondo) if redondo == int(redondo) else redondo
    return str(valor)


def consultar(tabla, filtros=None, excluir=None, agrupar=None, medidas=None, mostrar=None,
              ordenar=None, limite=30):
    """(filas, cuántas hay en total). Invalida si pide algo que no se abre."""
    if tabla not in TABLAS:
        raise Invalida(f"No hay tabla '{tabla}'. Son: {', '.join(TABLAS)}.")
    modelo = apps.get_model(TABLAS[tabla][0])
    por, muchos = _filtros(modelo, filtros)
    sin, muchos_sin = _filtros(modelo, excluir)
    consulta = modelo.objects.filter(**por)
    for camino, valor in sin.items():
        # De a uno: juntos solo quitarían lo que cumple todos a la vez
        consulta = consulta.exclude(**{camino: valor})
    limite = max(1, min(int(limite or 30), LIMITE))

    if agrupar or medidas:
        grupos = [_grupo(modelo, g) for g in agrupar or ()]
        cuentas = [_medida(modelo, m) for m in medidas or ["count"]]
        if muchos or any(g[1] for g in grupos) or any(c[2] for c in cuentas):
            # Sumar el total del pedido una vez por cada producto que trae
            # daría una cifra inflada sin ningún error a la vista
            raise Invalida(
                "Así se contaría lo mismo varias veces. Parte de la tabla del detalle (ventas en "
                "vez de pedidos, compras_detalle en vez de compras) y sigue desde ahí."
            )
        medidos = {alias: expresion for alias, expresion, _ in cuentas}
        if not grupos:
            return [{k: _valor(v) for k, v in consulta.aggregate(**medidos).items()}], 1
        columnas = [g[0] for g in grupos]
        consulta = consulta.order_by().values(*columnas).annotate(**medidos)
        ordenables = {*columnas, *medidos}
        orden = ordenar or ["-" + next(iter(medidos))]
    else:
        columnas = list(mostrar or ())
        if not columnas:
            columnas = [
                c for c in TABLAS[tabla][1].split()
                if not modelo._meta.get_field(c).is_relation
            ]
        for columna in columnas:
            # Por un "muchos" sale una fila por cada uno, que es lo que se pide ver
            _leer_camino(modelo, columna, PARTES_DE_FECHA)
        orden = ordenar or ["-id"]
        for camino in orden:
            _leer_camino(modelo, str(camino).lstrip("-"), PARTES_DE_FECHA)
        if muchos:
            consulta = modelo.objects.filter(pk__in=consulta.order_by().values("pk"))
        consulta = consulta.values(*columnas)
        ordenables = None

    criterios = []
    for camino in orden:
        # También como lo escribe en medidas: "-sum:quantity"
        limpio = str(camino).lstrip("-").replace(":", "_", 1)
        if ordenables is not None and limpio not in ordenables:
            raise Invalida(f"Solo se ordena por: {', '.join(sorted(ordenables))}.")
        baja = str(camino).startswith("-")
        # Lo vacío al final: "el más caro" no es el que no tiene precio
        criterios.append(
            F(limpio).desc(nulls_last=True) if baja else F(limpio).asc(nulls_last=True)
        )
    filas = list(consulta.order_by(*criterios)[:limite])
    total = len(filas) if len(filas) < limite else consulta.count()
    return [{k: _valor(v) for k, v in fila.items()} for fila in filas], total


def _caminos(*partes):
    for parte in partes:
        for camino in parte or ():
            yield str(camino).partition(":")[2] or str(camino)


def build_prompt():
    lineas = []
    abiertos = _abiertos()
    for nombre, (ruta, campos, nota) in TABLAS.items():
        modelo = apps.get_model(ruta)
        vistos = []
        for campo in campos.split():
            campo_ = modelo._meta.get_field(campo)
            if campo_.is_relation:
                vistos.append(f"{campo}->{abiertos[campo_.related_model][0]}")
            elif getattr(campo_, "choices", None):
                vistos.append(f"{campo}({'|'.join(str(c[0]) for c in campo_.choices)})")
            else:
                vistos.append(campo)
        lineas.append(f"- {nombre}{f' ({nota})' if nota else ''}: {', '.join(vistos)}")
    return PROMPT.format(tablas="\n".join(lineas))


def build_data_tools(turn=None):
    @tool
    def consultar_datos(
        tabla: str,
        filtros: dict | None = None,
        excluir: dict | None = None,
        agrupar: list[str] | None = None,
        medidas: list[str] | None = None,
        mostrar: list[str] | None = None,
        ordenar: list[str] | None = None,
        limite: int = 30,
    ) -> str:
        """Lee los datos del negocio con la consulta que armes. No cambia nada.

        Ejemplo, los clientes que más piden este año: tabla="pedidos",
        filtros={"created_at__year": 2026}, excluir={"status": "cancelled"},
        agrupar=["customer_name"], medidas=["count", "sum:total"],
        ordenar=["-count"], limite=10

        Args:
            tabla: una de tu lista
            filtros: {campo: valor}, con __gte, __lte, __in, __contains, __isnull...
            excluir: lo mismo, para dejar fuera
            agrupar: campos por los que se agrupa
            medidas: count, count_distinct:campo, sum:campo, avg:campo, min:campo, max:campo
            mostrar: sin agrupar, qué campos ver de cada fila
            ordenar: campos o medidas; con - de mayor a menor
            limite: cuántas filas, hasta 100
        """
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(f"SET LOCAL statement_timeout = {ESPERA_MS}")
                filas, total = consultar(
                    tabla, filtros, excluir, agrupar, medidas, mostrar, ordenar, limite
                )
                # Las pruebas corren todo dentro de una transacción de afuera,
                # donde el LOCAL seguiría vivo
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL statement_timeout = DEFAULT")
        except Invalida as error:
            return f"Esa consulta no sirve: {error}"
        except (FieldError, ValidationError, ValueError, TypeError) as error:
            return f"Esa consulta no sirve: {str(error)[:300]}"
        except DatabaseError:
            logger.warning("Falló consultar_datos en %s", tabla, exc_info=True)
            return "La base no pudo con esa consulta. Acórtala por fechas o prueba de otra forma."
        leidos = {c.split("__")[-1] for c in _caminos(agrupar, medidas, mostrar)}
        if turn is not None and (not (agrupar or medidas or mostrar) or leidos & DE_TERCEROS):
            turn.leyo_terceros = True
        if not filas:
            return "0 filas: nada cumple esos filtros."
        cabe, largo = [], 0
        for fila in filas:
            largo += len(json.dumps(fila, ensure_ascii=False)) + 1
            if largo > LARGO_RESPUESTA:
                break
            cabe.append(fila)
        aviso = f"{len(cabe)} de {total} filas"
        if len(cabe) < total:
            aviso += ". Hay más: NO sumes ni cuentes con esto; usa medidas o filtra"
        return f"[{aviso}]\n{json.dumps(cabe, ensure_ascii=False, separators=(',', ':'))}"

    return [consultar_datos]
