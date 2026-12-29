"""Gastos y compras de inventario anotados por WhatsApp.

Los números de `AgentSettings.bookkeeping_phones` le cuentan a Frosty lo que
gastaron ("pagué 40 mil de internet", la foto de una factura, una nota de voz)
y él lo deja anotado donde siempre: el gasto en `expenses` (sale en /gastos) y
la compra de insumos en `inventory` como orden de compra ya comprada (sube el
stock y el costo del insumo, igual que marcarla comprada desde el panel).

Reparto del trabajo, como en los pedidos: el modelo entiende y decide (qué
categoría, si es gasto o compra de inventario, cuál de los seis vinos), y el
código hace lo que no se le puede dejar a un modelo: sumar, validar montos y
fechas, y escribir. Toda cifra que el agente le repita a la persona sale de lo
que devuelven estas tools.

Por qué gasto y compra van por separado: el análisis del mes suma los dos
(`_calculate_operational_expenses` y `_calculate_inventory_expenses`). Anotar
los vinos como gasto Y como compra los contaría dos veces.
"""

import logging
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from difflib import SequenceMatcher

from django.db import models, transaction
from django.utils import timezone
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from apps.business.models import Business
from apps.expenses.models import ExpenseCategory, ExpenseKind, OperationalExpense
from apps.inventory.models import (
    PurchaseOrder,
    PurchaseOrderItem,
    RawMaterial,
    UnitOfMeasure,
)
from apps.search import matches_search, normalize_text

from apps.whatsapp.models import BookkeepingEntry

logger = logging.getLogger(__name__)

# Tools que escriben: el turno que las llama no se puede descartar y rehacer,
# o el gasto quedaría anotado dos veces (ver turno.MUTATING_TOOLS).
MUTATING = {"anotar_gasto", "anotar_compra", "anular_anotado"}

# Por debajo de esto, en pesos, casi seguro el modelo se comió los miles ("pagué
# 40 de internet" son 40.000; "le pagué 500 a Lili" son 500.000). Se devuelve
# para que pregunte, no se anota.
MONTO_MINIMO = Decimal("1000")

# Hasta cuántos días atrás se acepta una fecha sin pedir confirmación. Más
# atrás suele ser un año mal puesto (12/04 leído como abril).
DIAS_ATRAS_SIN_CONFIRMAR = 45

# Cuánto tiempo atrás se puede anular algo anotado por chat. Lo de antes se
# corrige desde el panel, donde se ve el contexto completo.
VENTANA_ANULAR = timedelta(days=7)

METODOS_PAGO = {
    "efectivo": OperationalExpense.PaymentMethod.CASH,
    "transferencia": OperationalExpense.PaymentMethod.TRANSFER,
    "tarjeta": OperationalExpense.PaymentMethod.CARD,
    "nequi": OperationalExpense.PaymentMethod.NEQUI,
    "daviplata": OperationalExpense.PaymentMethod.DAVIPLATA,
    "otro": OperationalExpense.PaymentMethod.OTHER,
}


def pesos(value):
    """Decimal -> '$120.000' (sin decimales, punto de miles como en Colombia)."""
    entero = int(Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return "$" + f"{entero:,}".replace(",", ".")


def _cantidad(value):
    """Decimal -> '4' o '1,5' (sin ceros de sobra)."""
    texto = f"{Decimal(value).normalize():f}"
    return texto.replace(".", ",")


def _decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


def _negocio(slug):
    """El negocio por su slug, o el principal si no se dijo. None si no existe."""
    slug = (slug or "").strip().lower()
    if not slug:
        return Business.get_main() or Business.objects.order_by("id").first()
    return Business.objects.filter(slug=slug).first()


def _negocios_validos():
    return ", ".join(Business.objects.filter(is_active=True).values_list("slug", flat=True))


def _fecha(texto):
    """'' -> hoy; 'YYYY-MM-DD' -> esa fecha. Devuelve (fecha, error)."""
    hoy = timezone.localdate()
    texto = (texto or "").strip()
    if not texto:
        return hoy, None
    try:
        fecha = date.fromisoformat(texto)
    except ValueError:
        return None, f"La fecha '{texto}' no es válida: pásala como AAAA-MM-DD (hoy es {hoy})."
    if fecha > hoy:
        return None, (
            f"La fecha {fecha} es futura (hoy es {hoy}). Aquí se anota lo que ya se "
            "gastó: confirma la fecha con la persona."
        )
    return fecha, None


def _aviso_fecha_vieja(fecha):
    if (timezone.localdate() - fecha).days > DIAS_ATRAS_SIN_CONFIRMAR:
        return (
            f"La fecha {fecha} es de hace más de {DIAS_ATRAS_SIN_CONFIRMAR} días. Si la "
            "persona no la dijo así de explícita, confírmala antes de anotar; si sí la "
            "dijo, vuelve a llamar con confirmar_fecha_vieja=True."
        )
    return None


def _momento(fecha):
    """La fecha como datetime con zona: ahora si es hoy, mediodía si es otro día."""
    if fecha == timezone.localdate():
        return timezone.now()
    return timezone.make_aware(datetime.combine(fecha, time(12, 0)))


def _quien(contact):
    nombre = contact.customer_name or contact.profile_name
    return f"{nombre} ({contact.phone})" if nombre else contact.phone


def _nota(contact, notas):
    base = f"Anotado por WhatsApp: {_quien(contact)}"
    notas = (notas or "").strip()
    return f"{base}\n{notas}" if notas else base


def categorias_prompt():
    """Las categorías activas tal como las ve el modelo para elegir una."""
    lineas = []
    for categoria in ExpenseCategory.objects.filter(is_active=True).order_by(
        "display_order", "name"
    ):
        tipo = "inversión" if categoria.kind == ExpenseKind.INVESTMENT else "gasto"
        detalle = f": {categoria.description}" if categoria.description else ""
        lineas.append(f"- {categoria.slug} ({categoria.name}, {tipo}){detalle}")
    return "\n".join(lineas) or "- (no hay categorías: no puedes anotar gastos)"


def negocios_prompt():
    principal = Business.get_main()
    lineas = []
    for negocio in Business.objects.filter(is_active=True).order_by("display_order", "id"):
        detalle = f", {negocio.description}" if negocio.description else ""
        marca = " (el de siempre si no dicen otro)" if principal and negocio.pk == principal.pk else ""
        lineas.append(f"- {negocio.slug}: {negocio.name}{detalle}{marca}")
    return "\n".join(lineas)


BOOKKEEPING_PROMPT = """

ANOTAR GASTOS Y COMPRAS: esta persona es del equipo de Frostbyte y puede pedirte que \
anotes plata que salió. Te lo cuenta escrito, en nota de voz o con la foto de una factura \
o un recibo. Lo que anotas sale en el panel (/gastos y /inventario) y entra a las \
cuentas del mes: anota solo lo que te dijo, nunca lo completes con suposiciones.

Hay dos cosas distintas y NUNCA se anota lo mismo en las dos (se contaría doble):
1. COMPRA DE INVENTARIO (anotar_compra): insumos que se guardan y se venden o se usan para \
preparar: licores, vinos, cervezas, gaseosas, agua, frutas, carnes, papas, salsas, \
bases, desechables y empaques del inventario. Ej: "compré 4 vinos a 120k", "20 aguas en \
los Andes". Antes de anotar busca cada producto con buscar_insumo y usa su id. Si hay \
varios parecidos (hay varios vinos) y no sabes cuál es, pregunta cuál, listando las \
opciones. Si no existe ninguno, pregunta si lo creas como insumo nuevo antes de crearlo.
2. GASTO (anotar_gasto): todo lo demás que no queda en el inventario: nómina y pagos al \
personal, servicios (luz, agua, internet), arriendo, aseo, gasolina, pasajes, \
publicidad, reparaciones, impuestos, y lo que dura años (neveras, sillas, obra), que es \
inversión. Elige tú la categoría de esta lista, por el sentido y no por palabras sueltas:
{categorias}
Si de verdad no encaja en ninguna, usa "other". Si dudas entre gasto e inventario, busca \
primero con buscar_insumo: si está en el inventario, es compra.

Negocios (el gasto o la compra es de uno de ellos):
{negocios}
Los insumos ya traen su negocio; en un gasto, si no dicen de cuál, es el de siempre.

PRECIOS Y CIFRAS: los montos van en pesos enteros ("120k", "120 lucas" y "120 mil" son \
120000; "1,2 palos" o "1.2 millones" son 1200000). En una compra, "4 vinos a 120k" \
suele ser el precio de CADA uno y "4 vinos por 120k" o "me costaron 120k" el total de \
los cuatro: pásalo como precio_unitario o precio_total según lo que entiendas, y si \
de verdad no se sabe, pregunta. Tú no sumas ni multiplicas: los totales los calcula la \
tool y tú copias sus cifras exactas.
FECHA: si no la dicen es hoy. "Ayer", "el lunes", "el 2" se pasan como AAAA-MM-DD \
mirando la fecha de hoy al final de este prompt.
MÉTODO DE PAGO: solo si lo dicen (efectivo, nequi, transferencia...). No lo preguntes.

CUÁNDO ANOTAR: si te lo dijeron escrito o por voz y está claro (qué y cuánto), anótalo \
de una, sin pedir confirmación, y responde en pocas líneas con lo que quedó: categoría o \
insumos, total y negocio. Si llegó por FOTO, primero dile lo que leíste (qué, cuánto, \
total) y anota cuando te diga que sí: leer una factura se equivoca más que escuchar. Si \
falta el monto, pregúntalo; no lo inventes. Una foto de una factura, recibo o lista de \
compras es para anotar, no para volverla sticker.
CORREGIR: si se equivocó o te equivocaste, ultimos_anotados muestra lo que anotó en esta \
semana y anular_anotado lo deshace (en la compra devuelve el stock). Para corregir \
una cifra se anula y se anota de nuevo, bien. Anular es para lo que se anotó por error: \
nunca lo hagas sin que te lo pida."""


def build_prompt():
    return BOOKKEEPING_PROMPT.format(
        categorias=categorias_prompt(),
        negocios=negocios_prompt(),
    )


def _bloquear_insumos(ids):
    """Bloquea las filas de esos insumos hasta el final de la transacción, en
    orden de id para que dos transacciones no se bloqueen en cruz."""
    ids = sorted(set(ids))
    if ids:
        list(RawMaterial.objects.select_for_update().filter(pk__in=ids).order_by("pk"))


def _costo_tras_anular(insumo, entrada, precio):
    """(costo, proveedor) que le queda al insumo al anular `entrada`, o None
    para no tocarlo.

    Anular una compra solo cambia el costo si esa compra fue lo ÚLTIMO que lo
    cambió. Si después hubo otra compra en pie (por chat o en el panel, aunque
    sea un ítem suelto de una orden pendiente) o un ajuste a mano (el costo ya
    no es `precio`), el costo actual es más nuevo y se queda.

    Si sí fue lo último, vuelve lo que había justo antes (`previous_costs`). Y
    si eso a su vez lo había puesto una compra por chat que ya se anuló, se
    sigue hacia atrás: sin eso, anular A y luego B dejaría vivo el precio de A.
    Todo va por el orden real en que se tocó el insumo, no por la fecha de la
    compra: una compra de ayer anotada hoy cambió el costo hoy.
    """
    clave = str(insumo.pk)
    previo = (entrada.previous_costs or {}).get(clave)
    if previo is None or insumo.cost_per_unit != precio:
        return None
    vivas = (
        PurchaseOrderItem.objects.filter(raw_material=insumo, is_purchased=True)
        .exclude(purchase_order__status=PurchaseOrder.Status.CANCELLED)
        .exclude(purchase_order_id=entrada.purchase_order_id)
    )
    if vivas.filter(updated_at__gt=entrada.created_at).exists():
        return None

    valor = (Decimal(previo["cost"]), previo.get("supplier", ""))
    limite = entrada.created_at
    while True:
        anterior = next(
            (
                e
                for e in BookkeepingEntry.objects.filter(
                    kind=BookkeepingEntry.Kind.PURCHASE,
                    purchase_order__status=PurchaseOrder.Status.CANCELLED,
                    created_at__lt=limite,
                    # Solo si seguía en pie cuando se tomó la foto: si ya se
                    # había anulado antes, la foto ya no la incluye y lo que
                    # guardó es un valor vigente (quizá un ajuste a mano).
                    cancelled_at__gt=limite,
                )
                .exclude(pk=entrada.pk)
                .order_by("-created_at", "-pk")
                if clave in (e.previous_costs or {})
            ),
            None,
        )
        if anterior is None or vivas.filter(updated_at__gt=anterior.created_at, updated_at__lt=limite).exists():
            return valor
        suyo = (
            PurchaseOrderItem.objects.filter(
                purchase_order_id=anterior.purchase_order_id, raw_material=insumo
            )
            .order_by("-pk")
            .values_list("actual_unit_price", flat=True)
            .first()
        )
        # Si el valor no es el que dejó esa compra anulada, entre las dos hubo
        # un ajuste a mano: ese ajuste es lo vigente.
        if suyo != valor[0]:
            return valor
        previo = anterior.previous_costs[clave]
        valor = (Decimal(previo["cost"]), previo.get("supplier", ""))
        limite = anterior.created_at


class ItemCompra(BaseModel):
    insumo_id: int | None = Field(
        None, description="ID del insumo (sale de buscar_insumo). Vacío solo si es nuevo."
    )
    insumo_nuevo: str = Field(
        "",
        description=(
            "Nombre del insumo a CREAR, solo si buscar_insumo no lo encontró y la persona "
            "dijo que sí lo creas. Va con negocio y unidad."
        ),
    )
    unidad: str = Field(
        "und", description="Unidad del insumo nuevo: und, kg, g, L, ml u oz. Ignorado si hay insumo_id."
    )
    cantidad: float = Field(description="Cuántas unidades se compraron (ej. 4, 1.5)")
    precio_unitario: float | None = Field(
        None, description="Precio en pesos de CADA unidad. Uno de los dos precios, no ambos."
    )
    precio_total: float | None = Field(
        None, description="Precio en pesos de TODA la cantidad junta. Uno de los dos precios, no ambos."
    )
    proveedor: str = Field("", description="Dónde se compró este item, si lo dijeron")


def build_bookkeeping_tools(contact):
    """Las tools de gastos y compras, ligadas a quien escribe."""

    @tool
    def anotar_gasto(
        descripcion: str,
        monto: float,
        categoria: str,
        fecha: str = "",
        metodo_pago: str = "",
        tipo: str = "",
        negocio: str = "",
        notas: str = "",
        confirmar_fecha_vieja: bool = False,
    ) -> str:
        """Anota un gasto ya pagado (sale en /gastos). NO para insumos del
        inventario: esos van con anotar_compra.

        Args:
            descripcion: qué se pagó, corto y claro como lo diría la persona ("Pago Lili", "Internet")
            monto: en pesos enteros (120k = 120000)
            categoria: el slug de una categoría de la lista del prompt
            fecha: AAAA-MM-DD; vacío = hoy
            metodo_pago: efectivo, nequi, daviplata, transferencia, tarjeta u otro; vacío si no lo dijo
            tipo: "inversion" si compra algo que dura años, "gasto" si no; vacío = lo que diga la categoría
            negocio: slug del negocio; vacío = el principal
            notas: detalle extra que dijo la persona (proveedor, a quién, por qué)
            confirmar_fecha_vieja: True solo si la persona dijo explícitamente una fecha de hace más de 45 días
        """
        descripcion = " ".join((descripcion or "").split())[:500]
        if not descripcion:
            return "Falta qué se pagó. Pregúntalo antes de anotar."
        valor = _decimal(monto)
        if valor is None or valor <= 0:
            return "Falta el monto (o no es un número). Pregúntalo; no lo inventes."
        valor = valor.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if valor < MONTO_MINIMO:
            return (
                f"{pesos(valor)} es muy poco para un gasto en pesos: casi seguro faltan los "
                "miles (40 = 40.000). Confírmalo con la persona y vuelve a llamar con el "
                "monto completo."
            )
        cat = ExpenseCategory.objects.filter(slug=(categoria or "").strip(), is_active=True).first()
        if cat is None:
            return (
                f"La categoría '{categoria}' no existe. Elige un slug de la lista del prompt "
                "(o 'other')."
            )
        biz = _negocio(negocio)
        if biz is None:
            return f"El negocio '{negocio}' no existe. Usa uno de: {_negocios_validos()}."
        dia, error = _fecha(fecha)
        if error:
            return error
        if not confirmar_fecha_vieja:
            aviso = _aviso_fecha_vieja(dia)
            if aviso:
                return aviso
        metodo = ""
        if (metodo_pago or "").strip():
            metodo = METODOS_PAGO.get(normalize_text(metodo_pago))
            if metodo is None:
                return (
                    f"Método de pago '{metodo_pago}' no válido. Usa uno de: "
                    f"{', '.join(METODOS_PAGO)}; o vacío si no lo dijo."
                )
        tipo_norm = normalize_text(tipo)
        if tipo_norm.startswith("inver"):
            kind = ExpenseKind.INVESTMENT
        elif tipo_norm.startswith("gasto") or tipo_norm.startswith("oper"):
            kind = ExpenseKind.OPERATIONAL
        else:
            kind = cat.kind

        with transaction.atomic():
            gasto = OperationalExpense.objects.create(
                business=biz,
                category=cat,
                kind=kind,
                description=descripcion,
                amount=valor,
                expense_date=dia,
                status=OperationalExpense.Status.PAID,
                paid_at=_momento(dia),
                payment_method=metodo,
                notes=_nota(contact, notas),
            )
            entrada = BookkeepingEntry.objects.create(
                contact=contact,
                kind=BookkeepingEntry.Kind.EXPENSE,
                expense=gasto,
                summary=f"{descripcion} ({cat.name})"[:500],
                total=valor,
            )
        logger.info("Gasto %s anotado por WhatsApp desde %s", gasto.expense_number, contact.phone)
        partes = [
            f"Gasto anotado (registro {entrada.pk}): {descripcion}",
            f"{pesos(valor)}",
            f"categoría {cat.name}",
            "inversión" if kind == ExpenseKind.INVESTMENT else "gasto operativo",
            biz.name,
            "hoy" if dia == timezone.localdate() else f"fecha {dia:%d/%m/%Y}",
        ]
        if metodo:
            partes.append(OperationalExpense.PaymentMethod(metodo).label.lower())
        return " · ".join(partes) + ". Díselo en una o dos líneas con estas cifras."

    @tool
    def buscar_insumo(nombre: str, negocio: str = "") -> str:
        """Busca un insumo del inventario por nombre para anotar una compra.
        Devuelve los parecidos con su id, unidad, negocio y último precio.

        Args:
            nombre: cómo lo dijo la persona ("vino", "aguas", "pechuga")
            negocio: slug del negocio para filtrar; vacío = todos
        """
        consulta = (nombre or "").strip()
        if not consulta:
            return "Dime qué insumo buscar."
        insumos = RawMaterial.objects.filter(is_active=True).select_related("unit", "business")
        if (negocio or "").strip():
            biz = _negocio(negocio)
            if biz is None:
                return f"El negocio '{negocio}' no existe. Usa uno de: {_negocios_validos()}."
            insumos = insumos.filter(business=biz)
        insumos = list(insumos)

        encontrados = [i for i in insumos if matches_search(consulta, i.name)]
        if not encontrados:
            # Plural, typo o palabra suelta: "vinos", "pechuga de poyo". Se
            # prueba palabra por palabra y luego por parecido.
            palabras = [p for p in normalize_text(consulta).split() if len(p) > 2]
            raices = {p[:-2] if p.endswith("es") else p[:-1] if p.endswith("s") else p for p in palabras}
            encontrados = [
                i for i in insumos if any(r and r in normalize_text(i.name) for r in raices)
            ]
        if not encontrados:
            objetivo = normalize_text(consulta)
            puntuados = sorted(
                ((SequenceMatcher(None, objetivo, normalize_text(i.name)).ratio(), i) for i in insumos),
                key=lambda par: par[0],
                reverse=True,
            )
            encontrados = [i for score, i in puntuados[:5] if score >= 0.5]
        if not encontrados:
            return (
                f"No hay ningún insumo parecido a '{consulta}'. Pregúntale si lo creas como "
                "insumo nuevo (con su negocio y unidad) o si es un gasto y no inventario."
            )
        lineas = [
            f"- id {i.pk}: {i.name} ({i.unit.abbreviation}) · {i.business.slug} · "
            f"último precio {pesos(i.cost_per_unit)}"
            + (f" · proveedor {i.supplier}" if i.supplier else "")
            for i in encontrados[:12]
        ]
        extra = f"\n(y {len(encontrados) - 12} más: afina la búsqueda)" if len(encontrados) > 12 else ""
        return "Insumos encontrados:\n" + "\n".join(lineas) + extra

    @tool
    def anotar_compra(
        items: list[ItemCompra],
        proveedor: str = "",
        fecha: str = "",
        notas: str = "",
        negocio: str = "",
        confirmar_fecha_vieja: bool = False,
    ) -> str:
        """Anota una compra de insumos del inventario ya hecha: queda como orden
        de compra comprada, sube el stock y actualiza el último precio de cada
        insumo. Si los insumos son de negocios distintos, crea una orden por
        negocio.

        Args:
            items: los insumos comprados, cada uno con su cantidad y UN precio (unitario o total)
            proveedor: dónde se compró todo, si lo dijeron (cada item puede traer el suyo)
            fecha: AAAA-MM-DD; vacío = hoy
            notas: detalle extra que dijo la persona
            negocio: solo para insumos NUEVOS: slug del negocio; vacío = el principal
            confirmar_fecha_vieja: True solo si la persona dijo explícitamente una fecha de hace más de 45 días
        """
        if not items:
            return "No hay items. Dime qué se compró."
        dia, error = _fecha(fecha)
        if error:
            return error
        if not confirmar_fecha_vieja:
            aviso = _aviso_fecha_vieja(dia)
            if aviso:
                return aviso

        unidades = {u.abbreviation.lower(): u for u in UnitOfMeasure.objects.all()}
        lineas = []  # (insumo o None, nombre nuevo, unidad, cantidad, precio unitario, proveedor)
        for numero, item in enumerate(items, start=1):
            cantidad = _decimal(item.cantidad)
            if cantidad is None or cantidad <= 0:
                return f"Item {numero}: la cantidad tiene que ser mayor que cero."
            # El stock guarda dos decimales: 0,125 se guardaría como 0,13 y el
            # total dicho no cuadraría con el guardado.
            if cantidad != cantidad.quantize(Decimal("0.01")):
                return (
                    f"Item {numero}: la cantidad {_cantidad(cantidad)} tiene más de dos decimales. "
                    "Pásala con máximo dos (o en otra unidad, ej. gramos en vez de kilos)."
                )
            unitario = _decimal(item.precio_unitario) if item.precio_unitario is not None else None
            total = _decimal(item.precio_total) if item.precio_total is not None else None
            if (unitario is None) == (total is None):
                return (
                    f"Item {numero}: pasa UN precio, precio_unitario (cada uno) o precio_total "
                    "(todos juntos). Si no sabes cuál de los dos dijo, pregúntale."
                )
            if unitario is None:
                unitario = total / cantidad
            unitario = unitario.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            subtotal = (unitario * cantidad).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            # El precio unitario se guarda con dos decimales: repartir un total
            # puede no dar exacto, y lo anotado tiene que ser lo que se pagó.
            if total is not None and abs(unitario * cantidad - total) >= 1:
                return (
                    f"Item {numero}: {pesos(total)} entre {_cantidad(cantidad)} no da un precio "
                    f"exacto por unidad (quedaría en {pesos(subtotal)}). Pregúntale cuánto costó "
                    "cada uno y pásalo como precio_unitario."
                )
            if unitario <= 0:
                return f"Item {numero}: falta el precio. Pregúntalo; no lo inventes."
            if subtotal < MONTO_MINIMO:
                return (
                    f"Item {numero}: {pesos(subtotal)} en total es muy poco en pesos, casi seguro "
                    "faltan los miles. Confírmalo con la persona."
                )
            prov = (item.proveedor or proveedor or "").strip()[:200]
            if item.insumo_id:
                insumo = (
                    RawMaterial.objects.filter(pk=item.insumo_id, is_active=True)
                    .select_related("unit", "business")
                    .first()
                )
                if insumo is None:
                    return f"Item {numero}: el insumo {item.insumo_id} no existe. Búscalo con buscar_insumo."
                lineas.append((insumo, "", None, cantidad, unitario, prov))
                continue
            nombre = " ".join((item.insumo_nuevo or "").split())[:200]
            if not nombre:
                return f"Item {numero}: falta el insumo_id (búscalo con buscar_insumo)."
            unidad = unidades.get((item.unidad or "und").strip().lower())
            if unidad is None:
                return (
                    f"Item {numero}: unidad '{item.unidad}' no válida. Usa una de: "
                    f"{', '.join(sorted(unidades))}."
                )
            lineas.append((None, nombre, unidad, cantidad, unitario, prov))

        biz_nuevos = _negocio(negocio)
        if biz_nuevos is None and any(insumo is None for insumo, *_ in lineas):
            return f"El negocio '{negocio}' no existe. Usa uno de: {_negocios_validos()}."

        momento = _momento(dia)
        por_negocio = {}
        # Costo y proveedor de cada insumo ANTES de esta compra, por orden, para
        # que anular devuelva el precio anterior y no deje vivo uno equivocado.
        previos = {}
        with transaction.atomic():
            # Todos los insumos se bloquean de una y en orden de id: dos compras
            # a la vez con los mismos insumos en distinto orden se esperarían
            # una a la otra para siempre y PostgreSQL abortaría una.
            _bloquear_insumos(insumo.pk for insumo, *_ in lineas if insumo is not None)
            for insumo, nombre, unidad, cantidad, unitario, prov in lineas:
                if insumo is None:
                    insumo, _ = RawMaterial.objects.get_or_create(
                        business=biz_nuevos,
                        name=nombre,
                        is_active=True,
                        defaults={"unit": unidad, "cost_per_unit": unitario, "supplier": prov},
                    )
                orden = por_negocio.get(insumo.business_id)
                if orden is None:
                    orden = PurchaseOrder.objects.create(
                        business=insumo.business,
                        status=PurchaseOrder.Status.PENDING,
                        notes=_nota(contact, notas),
                    )
                    por_negocio[insumo.business_id] = orden
                fila = PurchaseOrderItem.objects.create(
                    purchase_order=orden,
                    raw_material=insumo,
                    quantity_needed=cantidad,
                    estimated_unit_price=unitario,
                    supplier=prov,
                )
                # Igual que "marcar comprado" en el panel: stock, último
                # precio y proveedor del insumo, y totales de la orden.
                # Fila bloqueada hasta el final de la transacción: si el mismo
                # insumo viene en dos renglones, o otro número anota a la vez,
                # cada suma va sobre el stock que dejó la anterior.
                insumo = RawMaterial.objects.select_for_update(of=("self",)).select_related(
                    "unit", "business"
                ).get(pk=insumo.pk)
                previos.setdefault(orden.pk, {}).setdefault(
                    str(insumo.pk),
                    {"cost": str(insumo.cost_per_unit), "supplier": insumo.supplier},
                )
                fila.raw_material = insumo
                fila.mark_as_purchased(quantity=cantidad, price=unitario, supplier=prov, comprado_en=momento)

            resumenes = []
            gran_total = Decimal("0")
            for orden in por_negocio.values():
                orden.status = PurchaseOrder.Status.PURCHASED
                orden.purchased_at = momento
                orden.save(update_fields=["status", "purchased_at", "updated_at"])
                orden.calculate_totals()
                # El análisis del mes ubica la compra por created_at: una compra
                # de ayer anotada hoy tiene que caer en ayer.
                if dia != timezone.localdate():
                    PurchaseOrder.objects.filter(pk=orden.pk).update(created_at=momento)
                filas = list(orden.items.select_related("raw_material__unit"))
                detalle = ", ".join(
                    f"{_cantidad(f.quantity_purchased)} {f.raw_material.name} x "
                    f"{pesos(f.actual_unit_price)}"
                    for f in filas
                )
                entrada = BookkeepingEntry.objects.create(
                    contact=contact,
                    kind=BookkeepingEntry.Kind.PURCHASE,
                    purchase_order=orden,
                    summary=detalle[:500],
                    total=orden.actual_total,
                    previous_costs=previos.get(orden.pk, {}),
                )
                gran_total += orden.actual_total
                resumenes.append(
                    f"Compra anotada (registro {entrada.pk}) en {orden.business.name}: "
                    + "; ".join(
                        f"{_cantidad(f.quantity_purchased)} {f.raw_material.name} "
                        f"({f.raw_material.unit.abbreviation}) x {pesos(f.actual_unit_price)} = "
                        f"{pesos(f.quantity_purchased * f.actual_unit_price)}"
                        for f in filas
                    )
                    + f". Total {pesos(orden.actual_total)}."
                )
        logger.info("Compra anotada por WhatsApp desde %s: %s", contact.phone, pesos(gran_total))
        texto = "\n".join(resumenes)
        if len(resumenes) > 1:
            texto += f"\nEntre todo: {pesos(gran_total)}."
        if dia != timezone.localdate():
            texto += f"\nFecha {dia:%d/%m/%Y}."
        return texto + "\nEl stock ya subió. Díselo corto con estas cifras."

    @tool
    def ultimos_anotados() -> str:
        """Lo que esta persona anotó por chat en los últimos 7 días, con el
        número de registro para anularlo si hace falta."""
        desde = timezone.now() - VENTANA_ANULAR
        entradas = list(
            BookkeepingEntry.objects.filter(contact=contact, created_at__gte=desde)
            .select_related("expense__business", "purchase_order__business")
            .order_by("-created_at")[:15]
        )
        if not entradas:
            return "No ha anotado nada por chat en los últimos 7 días."
        lineas = []
        for entrada in entradas:
            cuando = timezone.localtime(entrada.created_at).strftime("%d/%m %H:%M")
            estado = " [ANULADO]" if entrada.cancelled_at else ""
            lineas.append(
                f"- registro {entrada.pk} · {cuando} · {entrada.get_kind_display()}: "
                f"{entrada.summary} · {pesos(entrada.total)}{estado}"
            )
        return "\n".join(lineas)

    @tool
    def anular_anotado(registro: int) -> str:
        """Deshace un gasto o una compra que esta persona anotó por chat por
        error (el número sale de la respuesta al anotar o de ultimos_anotados).
        El gasto queda cancelado; la compra queda cancelada y devuelve el stock.
        Solo cuando la persona lo pide.

        Args:
            registro: el número de registro
        """
        entrada = (
            BookkeepingEntry.objects.filter(pk=registro, contact=contact)
            .select_related("expense", "purchase_order")
            .first()
        )
        if entrada is None:
            return (
                f"No hay un registro {registro} anotado desde este chat. Míralos con "
                "ultimos_anotados; lo anotado desde el panel se corrige allá."
            )
        if entrada.cancelled_at:
            return f"El registro {registro} ya estaba anulado."
        if entrada.created_at < timezone.now() - VENTANA_ANULAR:
            return (
                f"El registro {registro} es de hace más de 7 días: eso se corrige desde el "
                "panel (/gastos o /inventario)."
            )
        with transaction.atomic():
            # Bloqueada y releída: dos anulaciones a la vez del mismo registro
            # no pueden devolver el stock dos veces.
            # of=("self",): las relaciones son opcionales (LEFT JOIN) y
            # PostgreSQL no bloquea ese lado de la unión.
            entrada = (
                BookkeepingEntry.objects.select_for_update(of=("self",))
                .select_related("expense", "purchase_order")
                .get(pk=entrada.pk)
            )
            if entrada.cancelled_at:
                return f"El registro {registro} ya estaba anulado."
            if entrada.kind == BookkeepingEntry.Kind.EXPENSE and entrada.expense:
                entrada.expense.mark_as_cancelled()
            elif entrada.kind == BookkeepingEntry.Kind.PURCHASE and entrada.purchase_order:
                orden = entrada.purchase_order
                # El precio que esta compra le dejó a cada insumo: el de su
                # último renglón, si el insumo venía en varios.
                precios = {}
                for fila in orden.items.filter(is_purchased=True).order_by("pk"):
                    precios[fila.raw_material_id] = fila.actual_unit_price
                _bloquear_insumos(precios)
                for insumo_id, precio in precios.items():
                    insumo = RawMaterial.objects.select_for_update().get(pk=insumo_id)
                    vigente = _costo_tras_anular(insumo, entrada, precio)
                    if vigente is not None:
                        insumo.cost_per_unit, insumo.supplier = vigente
                        insumo.save(update_fields=["cost_per_unit", "supplier", "updated_at"])
                for fila in orden.items.filter(is_purchased=True):
                    # Bloqueada y fresca: el mismo insumo puede venir en dos
                    # renglones, y otro número puede estar anotando a la vez
                    insumo = RawMaterial.objects.select_for_update().get(pk=fila.raw_material_id)
                    insumo.current_stock = max(
                        Decimal("0"), insumo.current_stock - (fila.quantity_purchased or 0)
                    )
                    insumo.save(update_fields=["current_stock", "updated_at"])
                    fila.is_purchased = False
                    fila.save(update_fields=["is_purchased", "updated_at"])
                orden.status = PurchaseOrder.Status.CANCELLED
                orden.save(update_fields=["status", "updated_at"])
            else:
                return (
                    f"El registro {registro} ya no existe en el panel (lo borraron allá). "
                    "No hay nada que anular."
                )
            entrada.cancelled_at = timezone.now()
            entrada.save(update_fields=["cancelled_at"])
        return f"Anulado el registro {registro}: {entrada.summary} ({pesos(entrada.total)})."

    return [anotar_gasto, buscar_insumo, anotar_compra, ultimos_anotados, anular_anotado]
