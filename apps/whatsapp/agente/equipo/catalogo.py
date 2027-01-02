"""La carta por WhatsApp: el dueño la maneja desde el chat.

Solo para los números de `AgentSettings.owner_phones`. Puede apagar y prender
productos, categorías y tamaños, cambiar precios, nombres, descripciones y
fotos, y crear productos y tamaños nuevos. Es el mismo cambio que hacerlo desde
el panel: lo apagado deja de salir en la carta y Frosty deja de venderlo en el
mismo instante (sus tools filtran por `is_active`, también de la categoría y
del negocio, ver tools.VENDIBLE).

Lo demás (borrar, mover de categoría, las opciones y el costeo por receta) va
por el puente al panel, que pide confirmación para borrar (panel.py).

Reparto del trabajo, como en los pedidos y los gastos: el modelo entiende y
elige (cuál limonada, qué tamaño), el código valida (precios en pesos
enteros, un cambio de precio grande pide confirmación, nombres repetidos) y
escribe. Cada cambio queda en `CatalogChange` con lo que había antes, para
deshacerlo sin que el modelo tenga que recordar el estado anterior.
"""

import io
import logging
import uuid
from datetime import timedelta
from decimal import Decimal
from difflib import SequenceMatcher

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from apps.products.models import Category, Product, ProductVariant
from apps.search import matches_search, normalize_text

from apps.whatsapp.models import CatalogChange, StickerDraft

logger = logging.getLogger(__name__)

# Tools que escriben (ver turno.MUTATING_TOOLS): rehacer el turno no las
# desharía, y crear un producto dos veces lo dejaría repetido en la carta.
MUTATING = {
    "activar_producto",
    "activar_categoria",
    "activar_tamano",
    "cambiar_foto_producto",
    "cambiar_precio",
    "renombrar",
    "cambiar_descripcion",
    "crear_producto",
    "agregar_tamano",
    "deshacer_cambio_carta",
}

# La foto pendiente sirve si llegó hace poco. La de hace dos horas casi seguro
# era para otra cosa (un sticker que no guardó, una factura).
FOTO_VIGENTE = timedelta(minutes=30)

# Lado más largo de la foto que se sube. La carta las muestra en tarjetas de
# celular; una foto de 4000 px solo hace lenta la página.
LADO_MAXIMO = 1600

VENTANA_DESHACER = timedelta(days=7)

# Precios en pesos. Por debajo del mínimo casi seguro se comió los miles ("a
# 15" son 15.000); por encima del máximo, un cero de más.
PRECIO_MINIMO = 1000
PRECIO_MAXIMO = 2_000_000
# Un cambio de precio de más de la mitad (para arriba o para abajo) se
# confirma: es el típico 1.500 por 15.000.
CAMBIO_GRANDE = Decimal("0.5")

MAX_TAMANOS = 6

PROMPT = """

LA CARTA POR CHAT: él puede manejar la carta desde aquí. Es lo mismo que hacerlo en el \
panel: lo que cambies se ve en la carta y en lo que tú vendes en ese instante.
- PREGUNTAS ("qué granizados tienen alcohol", "qué hay sin lácteos", "lo más barato", "qué está \
apagado"): ver_carta, con la categoría si es de una sola. Lee TODOS los productos que devuelve y \
decide por la descripción y los ingredientes, no solo por el nombre: casi ninguno dice en el \
nombre lo que lleva. Contesta con la lista completa de los que cumplen y su precio. Si de alguno \
no se sabe (sin descripción ni receta), dilo aparte; nunca digas que no hay sin haberla leído.
- Para cambiar algo, primero busca con buscar_en_carta y usa los ids que te devuelve (de producto, de \
categoría o de tamaño). Si hay varios parecidos (dos limonadas, una en cada negocio) y no \
sabes cuál es, pregunta cuál, listando las opciones.
- Apagar o prender un producto (activar_producto), un tamaño (activar_tamano) o una \
categoría completa (activar_categoria): si te lo pidió claro, hazlo de una y confírmaselo \
en una línea con lo que te devuelva la tool. "Ya no hay mango" es apagar el producto, no \
la categoría. Apagar una categoría oculta TODOS sus productos: si dijo un nombre que es a \
la vez categoría y producto, pregunta cuál de los dos.
- Precio (cambiar_precio): es por TAMAÑO. Si el producto tiene varios tamaños activos y \
no dijo cuál, pregunta. Los precios van en pesos enteros: "a 15" o "15 lucas" son 15000. \
Si la tool te pide confirmar porque el cambio es grande, repítele el precio de antes y el \
nuevo y espera su sí.
- Nombres (renombrar) y descripción (cambiar_descripcion): hazlo de una si es claro.
- Crear un producto (crear_producto): necesitas la categoría, el nombre y al menos un \
tamaño con su precio (si es de un solo tamaño, llámalo "Único"). Si no te dio \
descripción, escribe tú una corta y antojadora, sin inventar ingredientes que no dijo y \
sin gramos ni medidas. ANTES de crearlo muéstrale el resumen (nombre, categoría, \
descripción, tamaños y precios) y espera su sí: queda en la carta apenas lo crees. Para \
un tamaño más de un producto que ya existe, agregar_tamano.
- Foto (cambiar_foto_producto): usa la ÚLTIMA imagen que te mandó. Si la mandó \
diciendo de qué producto es ("esta es la nueva del mango biche"), cámbiala de una. Si \
mandó una imagen sin decir para qué, pregúntale si es para un producto, un sticker\
{o_factura}. Si acabas de crear un producto y te mandó su foto, pónsela.
- Deshacer: ultimos_cambios_carta y deshacer_cambio_carta (hasta 7 días). Sirve para \
todo lo anterior, también para volver a la foto o al precio de antes y para quitar un \
producto recién creado.
- Mover un producto de categoría se hace con panel_hacer. Borrarlo no hace falta: apagarlo lo \
saca de la carta. Crear categorías, las opciones (adiciones, salsas) y el costeo son desde la web."""


def build_prompt(keeps_books=False):
    return PROMPT.format(o_factura=" o una factura para anotar" if keeps_books else "")


def _estado(activo):
    return "activo" if activo else "APAGADO"


def _cop(valor):
    return f"${int(valor):,}".replace(",", ".")


def _nombre_limpio(nombre, maximo):
    return " ".join((nombre or "").split())[:maximo]


def _buscar(items, consulta, nombre):
    """Los items cuyo nombre se parece a la consulta, como en buscar_insumo."""
    encontrados = [i for i in items if matches_search(consulta, nombre(i))]
    if encontrados:
        return encontrados
    palabras = [p for p in normalize_text(consulta).split() if len(p) > 2]
    raices = {p[:-2] if p.endswith("es") else p[:-1] if p.endswith("s") else p for p in palabras}
    encontrados = [i for i in items if any(r and r in normalize_text(nombre(i)) for r in raices)]
    if encontrados:
        return encontrados
    objetivo = normalize_text(consulta)
    puntuados = sorted(
        ((SequenceMatcher(None, objetivo, normalize_text(nombre(i))).ratio(), i) for i in items),
        key=lambda par: par[0],
        reverse=True,
    )
    return [i for score, i in puntuados[:5] if score >= 0.5]


def _error_precio(precio):
    """None si el precio sirve; si no, qué decirle al modelo."""
    if precio < PRECIO_MINIMO:
        return (
            f"{_cop(precio)} es demasiado bajo para un precio. Seguramente son miles "
            f"({_cop(precio * 1000)}): pregúntale antes de cambiar nada."
        )
    if precio > PRECIO_MAXIMO:
        return f"{_cop(precio)} es demasiado alto: pregúntale si sobra un cero."
    return None


# Qué campo de qué objeto toca cada tipo de cambio, para deshacerlo.
CAMPOS = {
    CatalogChange.Kind.PRODUCT_ACTIVE: ("product", "is_active"),
    CatalogChange.Kind.CATEGORY_ACTIVE: ("category", "is_active"),
    CatalogChange.Kind.PRODUCT_IMAGE: ("product", "image_url"),
    CatalogChange.Kind.PRODUCT_NAME: ("product", "name"),
    CatalogChange.Kind.PRODUCT_DESCRIPTION: ("product", "description"),
    CatalogChange.Kind.CATEGORY_NAME: ("category", "name"),
    CatalogChange.Kind.VARIANT_NAME: ("variant", "name"),
    CatalogChange.Kind.VARIANT_PRICE: ("variant", "price"),
    CatalogChange.Kind.VARIANT_ACTIVE: ("variant", "is_active"),
}
MODELOS = {"product": Product, "category": Category, "variant": ProductVariant}


def _texto(campo, valor):
    """El valor de un campo como se guarda en la bitácora (y se compara)."""
    if campo == "price":
        return str(Decimal(valor).quantize(Decimal("0.01")))
    return str(valor)


def _valor(campo, texto):
    if campo == "is_active":
        return texto == "True"
    if campo == "price":
        return Decimal(texto)
    return texto


def _etiqueta(objeto):
    if isinstance(objeto, ProductVariant):
        return f"{objeto.product.name} {objeto.name}"
    return objeto.name


def _bloquear_padre(objeto):
    """Candado del negocio (productos y categorías) o del producto (tamaños)
    antes de mirar si un nombre está libre. Sin él, dos cambios al tiempo
    pasarían los dos la revisión y dejarían el nombre repetido. Va siempre
    ANTES del candado del objeto, en todas las tools, para no cruzarse."""
    from apps.business.models import Business

    if isinstance(objeto, ProductVariant):
        Product.objects.select_for_update().filter(pk=objeto.product_id).first()
    else:
        Business.objects.select_for_update().filter(pk=objeto.business_id).first()


def _nombre_ocupado(objeto, nombre):
    """Otro producto o categoría del mismo negocio, u otro tamaño del mismo
    producto, que ya se llama así (sin mirar tildes ni mayúsculas)."""
    if isinstance(objeto, ProductVariant):
        hermanos = ProductVariant.objects.filter(product_id=objeto.product_id)
    else:
        hermanos = type(objeto).objects.filter(business_id=objeto.business_id)
    buscado = normalize_text(nombre)
    return next(
        (h for h in hermanos.exclude(pk=objeto.pk) if normalize_text(h.name) == buscado), None
    )


def _registrar(contact, kind, objeto, antes, despues, **destino):
    """Deja el cambio en la bitácora. Va dentro de la misma transacción."""
    campo = CAMPOS[kind][1] if kind in CAMPOS else None
    return CatalogChange.objects.create(
        contact=contact,
        kind=kind,
        before=_texto(campo, antes) if campo else str(antes),
        after=_texto(campo, despues) if campo else str(despues),
        target_updated_at=objeto.updated_at,
        label=_etiqueta(objeto)[:200],
        **destino,
    )


def _cambiar(contact, kind, objeto, valor):
    """Cambia un campo del objeto (ya bloqueado) y lo registra."""
    donde, campo = CAMPOS[kind]
    antes = getattr(objeto, campo)
    setattr(objeto, campo, valor)
    objeto.save(update_fields=[campo, "updated_at"])
    return _registrar(contact, kind, objeto, antes, valor, **{donde: objeto})


def _foto_jpeg(data):
    """La imagen tal como llegó por WhatsApp, enderezada, achicada y en JPEG.

    Devuelve (bytes, content_type, extensión). Si trae transparencia se deja
    en PNG para no ponerle fondo negro.
    """
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(data)) as original:
        imagen = ImageOps.exif_transpose(original)
        imagen.thumbnail((LADO_MAXIMO, LADO_MAXIMO))
        salida = io.BytesIO()
        tiene_alfa = imagen.mode in ("RGBA", "LA") or (
            imagen.mode == "P" and "transparency" in imagen.info
        )
        if tiene_alfa:
            imagen.convert("RGBA").save(salida, format="PNG", optimize=True)
            return salida.getvalue(), "image/png", "png"
        imagen.convert("RGB").save(salida, format="JPEG", quality=88, optimize=True)
        return salida.getvalue(), "image/jpeg", "jpg"


def _subir_foto(data):
    """Sube la foto a R2, como el panel, y devuelve la URL pública."""
    from apps.products.services import R2UploadService

    contenido, content_type, ext = _foto_jpeg(data)
    archivo = SimpleUploadedFile(
        f"whatsapp_{uuid.uuid4().hex[:8]}.{ext}", contenido, content_type=content_type
    )
    return R2UploadService().upload(archivo)


def _ingredientes(producto):
    """Lo que lleva, según las recetas del equipo y las del inventario."""
    nombres = [
        i.name for receta in producto.recipe_books.all() if receta.is_active
        for i in receta.ingredients.all()
    ]
    nombres += [r.raw_material.name for v in producto.variants.all() for r in v.recipe_items.all()]
    return list({normalize_text(n): n.strip() for n in nombres}.values())


def _carta_entera(categoria=""):
    categorias = list(
        Category.objects.select_related("business")
        .prefetch_related(
            "products__variants__recipe_items__raw_material",
            "products__recipe_books__ingredients",
            "products__modifier_links__group__options",
        )
        .order_by("business__display_order", "display_order", "name")
    )
    if (categoria or "").strip():
        elegidas = _buscar(categorias, categoria.strip(), lambda c: c.name)
        if not elegidas:
            return (
                f"No hay una categoría '{categoria}'. Son: "
                f"{', '.join(c.name for c in categorias)}. Sin categoría devuelve todo."
            )
        categorias = elegidas
    lineas = []
    for cat in categorias:
        productos = sorted(cat.products.all(), key=lambda p: (not p.is_active, p.name))
        if not productos:
            continue
        apagada = "" if cat.is_active else " · CATEGORÍA APAGADA, no se vende nada de ella"
        lineas.append(f"[{cat.name} · {cat.business.name}]{apagada}")
        for producto in productos:
            estado = "" if producto.is_active else " (APAGADO)"
            if producto.is_coming_soon:
                estado += " (próximamente)"
            precios = "; ".join(
                f"{v.name} {_cop(v.price)}{'' if v.is_active else ' (APAGADO)'}"
                for v in sorted(producto.variants.all(), key=lambda v: v.price)
            ) or "sin tamaños"
            partes = [f"- {producto.name}{estado}: {precios}"]
            descripcion = " ".join((producto.description or "").split())
            partes.append(descripcion or "sin descripción")
            ingredientes = _ingredientes(producto)
            if ingredientes:
                partes.append(f"lleva: {', '.join(ingredientes)}")
            opciones = [
                f"{enlace.group.name} ({', '.join(o.name for o in enlace.group.options.all() if o.is_active)})"
                for enlace in producto.modifier_links.all()
                if enlace.is_active and enlace.group.is_active
            ]
            if opciones:
                partes.append(f"opciones: {'; '.join(opciones)}")
            lineas.append(" · ".join(partes))
    return "\n".join(lineas) or "La carta está vacía."


class Tamano(BaseModel):
    nombre: str = Field(description='Nombre del tamaño: "Grande", "Personal", "Único"...')
    precio: int = Field(description="Precio de venta en pesos enteros (15000, no 15)")


def build_catalog_tools(contact):
    """Las tools de la carta, atadas al contacto (el dueño) que escribe."""

    @tool
    def ver_carta(categoria: str = "") -> str:
        """La carta para contestar preguntas: todos los productos, prendidos y
        apagados, con descripción, precios, opciones e ingredientes de su
        receta. Para saber qué lleva o qué no lleva algo, es esta.

        Args:
            categoria: solo esa ("granizados"); vacío, la carta entera
        """
        return _carta_entera(categoria)

    @tool
    def buscar_en_carta(texto: str) -> str:
        """Busca productos y categorías de la carta por NOMBRE, para cambiarlos:
        trae sus ids, estado, foto y tamaños con precio, INCLUIDOS los apagados.
        No mira descripciones ni ingredientes: para eso es ver_carta.

        Args:
            texto: cómo lo dijo el dueño ("mango", "micheladas", "salchipapa")
        """
        consulta = (texto or "").strip()
        if not consulta:
            return "Dime qué buscar."
        categorias = list(Category.objects.select_related("business"))
        productos = list(
            Product.objects.select_related("category", "business").prefetch_related("variants")
        )
        cats = _buscar(categorias, consulta, lambda c: c.name)[:6]
        prods = _buscar(productos, consulta, lambda p: p.name)[:12]
        if not cats and not prods:
            return (
                f"No hay nada en la carta que se LLAME parecido a '{consulta}'. Si es algo que "
                "llevan los productos (alcohol, leche, un ingrediente), míralo con ver_carta."
            )
        lineas = []
        for categoria in cats:
            total = categoria.products.count()
            activos = categoria.products.filter(is_active=True).count()
            lineas.append(
                f"- CATEGORÍA id {categoria.pk}: {categoria.name} ({categoria.business.name}) · "
                f"{_estado(categoria.is_active)} · {activos} de {total} productos activos"
            )
        for producto in prods:
            extra = []
            if not producto.category.is_active:
                extra.append(f"su categoría {producto.category.name} está APAGADA")
            if producto.is_coming_soon:
                extra.append("sale como Próximamente")
            extra.append("con foto" if producto.image_url else "sin foto")
            tamanos = "; ".join(
                f"{v.name} {_cop(v.price)} (tamaño id {v.pk}{'' if v.is_active else ', APAGADO'})"
                for v in sorted(producto.variants.all(), key=lambda v: v.price)
            ) or "sin tamaños"
            lineas.append(
                f"- PRODUCTO id {producto.pk}: {producto.name} ({producto.category.name}, "
                f"{producto.business.name}) · {_estado(producto.is_active)} · "
                f"{', '.join(extra)} · tamaños: {tamanos}"
            )
        return "\n".join(lineas)

    @tool
    def activar_producto(producto_id: int, activo: bool) -> str:
        """Prende (activo=true) o apaga (activo=false) un producto de la carta.
        Apagado deja de salir en la carta y de venderse por WhatsApp.

        Args:
            producto_id: el id que devolvió buscar_en_carta
            activo: true para prenderlo, false para apagarlo
        """
        with transaction.atomic():
            producto = (
                Product.objects.select_for_update(of=("self",))
                .select_related("category")
                .filter(pk=producto_id)
                .first()
            )
            if producto is None:
                return "Ese producto no existe. Búscalo con buscar_en_carta."
            if producto.is_active == activo:
                return f"{producto.name} ya estaba {_estado(activo)}. No cambié nada."
            cambio = _cambiar(contact, CatalogChange.Kind.PRODUCT_ACTIVE, producto, activo)
        texto = f"{producto.name} quedó {_estado(activo)} (cambio {cambio.pk})."
        if activo and not producto.category.is_active:
            texto += (
                f" Ojo: su categoría {producto.category.name} está apagada, así que no "
                "sale en la carta hasta que la prendas."
            )
        if activo and not producto.variants.filter(is_active=True).exists():
            texto += " Ojo: no tiene ningún tamaño activo, así que no se puede pedir."
        return texto

    @tool
    def activar_categoria(categoria_id: int, activo: bool) -> str:
        """Prende o apaga una categoría completa: apagada, NINGUNO de sus
        productos sale en la carta ni se vende por WhatsApp.

        Args:
            categoria_id: el id que devolvió buscar_en_carta
            activo: true para prenderla, false para apagarla
        """
        with transaction.atomic():
            categoria = Category.objects.select_for_update().filter(pk=categoria_id).first()
            if categoria is None:
                return "Esa categoría no existe. Búscala con buscar_en_carta."
            if categoria.is_active == activo:
                return f"La categoría {categoria.name} ya estaba {_estado(activo)}. No cambié nada."
            cambio = _cambiar(contact, CatalogChange.Kind.CATEGORY_ACTIVE, categoria, activo)
        activos = categoria.products.filter(is_active=True).count()
        if activo:
            return (
                f"La categoría {categoria.name} quedó activa (cambio {cambio.pk}): vuelven a "
                f"salir sus {activos} productos activos."
            )
        return (
            f"La categoría {categoria.name} quedó APAGADA (cambio {cambio.pk}): se ocultaron "
            f"sus {activos} productos activos."
        )

    @tool
    def activar_tamano(tamano_id: int, activo: bool) -> str:
        """Prende o apaga un solo tamaño de un producto ("ya no hay personal").
        El producto sigue en la carta con sus otros tamaños.

        Args:
            tamano_id: el id de tamaño que devolvió buscar_en_carta
            activo: true para prenderlo, false para apagarlo
        """
        with transaction.atomic():
            variante = (
                ProductVariant.objects.select_for_update(of=("self",))
                .select_related("product")
                .filter(pk=tamano_id)
                .first()
            )
            if variante is None:
                return "Ese tamaño no existe. Búscalo con buscar_en_carta."
            nombre = _etiqueta(variante)
            if variante.is_active == activo:
                return f"{nombre} ya estaba {_estado(activo)}. No cambié nada."
            cambio = _cambiar(contact, CatalogChange.Kind.VARIANT_ACTIVE, variante, activo)
            quedan = variante.product.variants.filter(is_active=True).count()
        texto = f"{nombre} quedó {_estado(activo)} (cambio {cambio.pk})."
        if not activo and quedan == 0:
            texto += " Ojo: el producto ya no tiene ningún tamaño activo, así que no se puede pedir."
        return texto

    @tool
    def cambiar_precio(tamano_id: int, precio: int, confirmar_cambio_grande: bool = False) -> str:
        """Cambia el precio de venta de UN tamaño de un producto.

        Args:
            tamano_id: el id de tamaño que devolvió buscar_en_carta
            precio: precio nuevo en pesos enteros (15000, no 15)
            confirmar_cambio_grande: true solo si la tool ya te pidió confirmar
                y el dueño dijo que sí
        """
        error = _error_precio(precio)
        if error:
            return error
        nuevo = Decimal(precio).quantize(Decimal("0.01"))
        with transaction.atomic():
            variante = (
                ProductVariant.objects.select_for_update(of=("self",))
                .select_related("product")
                .filter(pk=tamano_id)
                .first()
            )
            if variante is None:
                return "Ese tamaño no existe. Búscalo con buscar_en_carta."
            nombre = _etiqueta(variante)
            anterior = variante.price or Decimal("0")
            if anterior == nuevo:
                return f"{nombre} ya costaba {_cop(nuevo)}. No cambié nada."
            if (
                anterior > 0
                and abs(nuevo - anterior) / anterior > CAMBIO_GRANDE
                and not confirmar_cambio_grande
            ):
                return (
                    f"Es un cambio grande: {nombre} pasa de {_cop(anterior)} a {_cop(nuevo)}. "
                    "Confírmaselo y, si dice que sí, vuelve a llamar con "
                    "confirmar_cambio_grande=true."
                )
            cambio = _cambiar(contact, CatalogChange.Kind.VARIANT_PRICE, variante, nuevo)
        return (
            f"{nombre} pasó de {_cop(anterior)} a {_cop(nuevo)} (cambio {cambio.pk}). Los "
            "pedidos ya hechos conservan su precio."
        )

    @tool
    def renombrar(tipo: str, id: int, nombre: str) -> str:
        """Le cambia el nombre a un producto, una categoría o un tamaño.

        Args:
            tipo: "producto", "categoria" o "tamano"
            id: el id que devolvió buscar_en_carta para ese tipo
            nombre: el nombre nuevo, tal como debe salir en la carta
        """
        tipos = {
            "producto": (Product, CatalogChange.Kind.PRODUCT_NAME, 200),
            "categoria": (Category, CatalogChange.Kind.CATEGORY_NAME, 100),
            "tamano": (ProductVariant, CatalogChange.Kind.VARIANT_NAME, 100),
        }
        clave = normalize_text(tipo).replace(" ", "")
        if clave not in tipos:
            return 'El tipo tiene que ser "producto", "categoria" o "tamano".'
        modelo, kind, maximo = tipos[clave]
        nuevo = _nombre_limpio(nombre, maximo)
        if len(nuevo) < 2:
            return "Falta el nombre nuevo."
        with transaction.atomic():
            sin_candado = modelo.objects.filter(pk=id).first()
            if sin_candado is None:
                return f"Ese {tipo} no existe. Búscalo con buscar_en_carta."
            _bloquear_padre(sin_candado)
            consulta = modelo.objects.select_for_update(of=("self",))
            if modelo is ProductVariant:
                consulta = consulta.select_related("product")
            objeto = consulta.filter(pk=id).first()
            if objeto is None:
                return f"Ese {tipo} no existe. Búscalo con buscar_en_carta."
            anterior = _etiqueta(objeto)
            if objeto.name == nuevo:
                return f"Ya se llamaba {nuevo}. No cambié nada."
            repetido = _nombre_ocupado(objeto, nuevo)
            if repetido is not None:
                return (
                    f"Ya hay otro con ese nombre ({repetido.name}, id {repetido.pk}). "
                    "Pregúntale qué quiere hacer."
                )
            cambio = _cambiar(contact, kind, objeto, nuevo)
        return f"{anterior} ahora se llama {nuevo} (cambio {cambio.pk})."

    @tool
    def cambiar_descripcion(producto_id: int, descripcion: str) -> str:
        """Cambia la descripción de un producto (el texto que sale en la carta).

        Args:
            producto_id: el id que devolvió buscar_en_carta
            descripcion: la descripción nueva completa
        """
        nueva = " ".join((descripcion or "").split())
        if len(nueva) < 5:
            return "Falta la descripción nueva."
        with transaction.atomic():
            producto = Product.objects.select_for_update().filter(pk=producto_id).first()
            if producto is None:
                return "Ese producto no existe. Búscalo con buscar_en_carta."
            if producto.description == nueva:
                return "Ya tenía esa descripción. No cambié nada."
            cambio = _cambiar(contact, CatalogChange.Kind.PRODUCT_DESCRIPTION, producto, nueva)
        return f"Descripción de {producto.name} actualizada (cambio {cambio.pk})."

    @tool
    def crear_producto(
        categoria_id: int,
        nombre: str,
        descripcion: str,
        tamanos: list[Tamano],
        proximamente: bool = False,
    ) -> str:
        """Crea un producto nuevo en la carta, ya activo, con sus tamaños y
        precios. Solo después de que el dueño confirmó el resumen.

        Args:
            categoria_id: el id de la categoría (de buscar_en_carta)
            nombre: nombre del producto como sale en la carta
            descripcion: descripción corta para la carta
            tamanos: los tamaños con su precio; el primero queda por defecto
            proximamente: true si debe salir como "Próximamente" y no venderse aún
        """
        nombre = _nombre_limpio(nombre, 200)
        descripcion = " ".join((descripcion or "").split())
        if len(nombre) < 2:
            return "Falta el nombre del producto."
        if len(descripcion) < 5:
            return "Falta la descripción. Escribe una corta y muéstrasela antes de crear."
        if not tamanos:
            return 'Falta al menos un tamaño con su precio (si es uno solo, "Único").'
        if len(tamanos) > MAX_TAMANOS:
            return f"Son demasiados tamaños (máximo {MAX_TAMANOS})."
        limpios = []
        for tamano in tamanos:
            nombre_tamano = _nombre_limpio(tamano.nombre, 100) or "Único"
            error = _error_precio(tamano.precio)
            if error:
                return f"{nombre_tamano}: {error}"
            limpios.append((nombre_tamano, Decimal(tamano.precio)))
        if len({normalize_text(n) for n, _ in limpios}) != len(limpios):
            return "Hay dos tamaños con el mismo nombre."
        with transaction.atomic():
            sin_candado = Category.objects.filter(pk=categoria_id).first()
            if sin_candado is None:
                return "Esa categoría no existe. Búscala con buscar_en_carta."
            # El candado del negocio serializa dos creaciones o renombres al
            # mismo nombre al tiempo (un turno repetido, dos dueños).
            _bloquear_padre(sin_candado)
            categoria = Category.objects.select_for_update().filter(pk=categoria_id).first()
            if categoria is None:
                return "Esa categoría no existe. Búscala con buscar_en_carta."
            repetido = next(
                (
                    p
                    for p in Product.objects.filter(business_id=categoria.business_id)
                    if normalize_text(p.name) == normalize_text(nombre)
                ),
                None,
            )
            if repetido is not None:
                return (
                    f"Ya existe {repetido.name} (id {repetido.pk}, "
                    f"{_estado(repetido.is_active)}). Pregúntale si es ese."
                )
            producto = Product.objects.create(
                category=categoria,
                name=nombre,
                description=descripcion,
                is_coming_soon=proximamente,
            )
            for i, (nombre_tamano, precio) in enumerate(limpios):
                ProductVariant.objects.create(
                    product=producto, name=nombre_tamano, price=precio, is_default=i == 0
                )
            producto.refresh_from_db(fields=["updated_at"])
            cambio = _registrar(
                contact, CatalogChange.Kind.PRODUCT_CREATED, producto, "", producto.pk,
                product=producto, category=categoria,
            )
        precios = ", ".join(f"{n} {_cop(p)}" for n, p in limpios)
        return (
            f"Creado {producto.name} (producto id {producto.pk}, cambio {cambio.pk}) en "
            f"{categoria.name}: {precios}. "
            + ("Sale como Próximamente. " if proximamente else "Ya sale en la carta. ")
            + "Todavía no tiene foto: si te mandó una, pónsela con cambiar_foto_producto. "
            "Las opciones (adiciones) y el costeo se configuran en el panel."
        )

    @tool
    def agregar_tamano(producto_id: int, nombre: str, precio: int) -> str:
        """Agrega un tamaño nuevo, con su precio, a un producto que ya existe.

        Args:
            producto_id: el id que devolvió buscar_en_carta
            nombre: nombre del tamaño ("Personal", "Para 2", "Jarra")
            precio: precio en pesos enteros
        """
        nombre = _nombre_limpio(nombre, 100)
        if len(nombre) < 2:
            return "Falta el nombre del tamaño."
        error = _error_precio(precio)
        if error:
            return error
        with transaction.atomic():
            producto = Product.objects.select_for_update().filter(pk=producto_id).first()
            if producto is None:
                return "Ese producto no existe. Búscalo con buscar_en_carta."
            repetido = next(
                (v for v in producto.variants.all() if normalize_text(v.name) == normalize_text(nombre)),
                None,
            )
            if repetido is not None:
                return (
                    f"{producto.name} ya tiene el tamaño {repetido.name} (tamaño id {repetido.pk}, "
                    f"{_cop(repetido.price)}). Si es cambiarle el precio, usa cambiar_precio."
                )
            variante = ProductVariant.objects.create(
                product=producto,
                name=nombre,
                price=Decimal(precio),
                is_default=not producto.variants.exists(),
            )
            cambio = _registrar(
                contact, CatalogChange.Kind.VARIANT_CREATED, variante, "", variante.pk,
                variant=variante, product=producto,
            )
        return f"{producto.name} ya tiene el tamaño {nombre} a {_cop(precio)} (cambio {cambio.pk})."

    @tool
    def cambiar_foto_producto(producto_id: int) -> str:
        """Pone como foto del producto la ÚLTIMA imagen que te mandó el dueño.
        La foto anterior se guarda por si quiere volver a ella.

        Args:
            producto_id: el id que devolvió buscar_en_carta
        """
        draft = StickerDraft.objects.filter(contact=contact).first()
        if draft is None or draft.kind != StickerDraft.Kind.IMAGE:
            return "No tengo ninguna foto suya. Pídele que te mande la foto del producto."
        if timezone.now() - draft.created_at > FOTO_VIGENTE:
            return (
                "La última foto que mandó es de hace más de 30 minutos y puede ser de otra "
                "cosa. Pídele que la mande otra vez."
            )
        if not Product.objects.filter(pk=producto_id).exists():
            return "Ese producto no existe. Búscalo con buscar_en_carta."
        if not settings.R2_BUCKET_NAME:
            return "No se pueden subir fotos ahora (falta configurar el almacenamiento)."
        try:
            url = _subir_foto(bytes(draft.data))
        except Exception:
            logger.exception("No se pudo subir la foto del producto %s", producto_id)
            return (
                "No se pudo subir la foto. Dile que lo intente de nuevo o que la suba desde "
                "el panel."
            )
        with transaction.atomic():
            producto = Product.objects.select_for_update().filter(pk=producto_id).first()
            if producto is None:
                return "Ese producto ya no existe."
            cambio = _cambiar(contact, CatalogChange.Kind.PRODUCT_IMAGE, producto, url)
            # Consumida: que la próxima no se vuelva a usar sin querer
            # (si mientras tanto llegó otra foto, esa se queda)
            StickerDraft.objects.filter(pk=draft.pk, created_at=draft.created_at).delete()
        return f"Listo, {producto.name} ya tiene la foto nueva en la carta (cambio {cambio.pk})."

    @tool
    def ultimos_cambios_carta() -> str:
        """Lo que el dueño cambió en la carta por chat en los últimos 7 días,
        con el número de cambio para deshacerlo."""
        desde = timezone.now() - VENTANA_DESHACER
        cambios = list(
            CatalogChange.objects.filter(contact=contact, created_at__gte=desde)
            .order_by("-created_at")[:15]
        )
        if not cambios:
            return "No ha cambiado nada de la carta por chat en los últimos 7 días."
        lineas = []
        for cambio in cambios:
            cuando = timezone.localtime(cambio.created_at).strftime("%d/%m %H:%M")
            lineas.append(
                f"- cambio {cambio.pk} · {cuando} · {_describir(cambio)}"
                f"{' [DESHECHO]' if cambio.reverted_at else ''}"
            )
        return "\n".join(lineas)

    @tool
    def deshacer_cambio_carta(cambio: int) -> str:
        """Devuelve la carta a como estaba antes de un cambio hecho por chat:
        el estado, el nombre, el precio, la descripción, la foto anterior, o
        quita un producto o tamaño recién creado. Solo cuando el dueño lo pide.

        Args:
            cambio: el número de cambio (sale al hacerlo o de ultimos_cambios_carta)
        """
        with transaction.atomic():
            registro = (
                CatalogChange.objects.select_for_update(of=("self",))
                .filter(pk=cambio, contact=contact)
                .first()
            )
            if registro is None:
                return "Ese cambio no existe o no lo hizo él. Revisa con ultimos_cambios_carta."
            if registro.reverted_at:
                return "Ese cambio ya estaba deshecho."
            if timezone.now() - registro.created_at > VENTANA_DESHACER:
                return "Ese cambio tiene más de 7 días: se corrige desde el panel."
            if registro.kind in (
                CatalogChange.Kind.PRODUCT_CREATED,
                CatalogChange.Kind.VARIANT_CREATED,
            ):
                error = _quitar_creado(registro)
                if error:
                    return error
            else:
                donde, campo = CAMPOS[registro.kind]
                if campo == "name":
                    sin_candado = (
                        MODELOS[donde].objects.filter(pk=getattr(registro, f"{donde}_id")).first()
                    )
                    if sin_candado is not None:
                        _bloquear_padre(sin_candado)
                objeto = (
                    MODELOS[donde]
                    .objects.select_for_update()
                    .filter(pk=getattr(registro, f"{donde}_id"))
                    .first()
                )
                if objeto is None:
                    return "Eso ya no existe en la carta."
                actual = _texto(campo, getattr(objeto, campo))
                if actual != registro.after or objeto.updated_at != registro.target_updated_at:
                    # Alguien lo tocó después (otro cambio por chat, un deshacer o
                    # el panel): devolverlo a lo de antes pisaría eso sin que nadie
                    # lo sepa. Comparar solo el valor no basta: apagar, prender y
                    # volver a apagar deja el mismo valor que el primer cambio.
                    return (
                        f"{_nombre_de(registro)} cambió otra vez después de eso, así que no lo "
                        "toqué. Dile cómo está ahora y pregúntale qué quiere."
                    )
                if campo == "name":
                    repetido = _nombre_ocupado(objeto, registro.before)
                    if repetido is not None:
                        return (
                            f"No puedo devolverle el nombre {registro.before}: ahora lo tiene "
                            f"otro (id {repetido.pk}). Pregúntale qué quiere hacer."
                        )
                setattr(objeto, campo, _valor(campo, registro.before))
                objeto.save(update_fields=[campo, "updated_at"])
            registro.reverted_at = timezone.now()
            registro.save(update_fields=["reverted_at"])
        return f"Deshecho: {_describir(registro, deshecho=True)}."

    return [
        ver_carta,
        buscar_en_carta,
        activar_producto,
        activar_categoria,
        activar_tamano,
        cambiar_precio,
        renombrar,
        cambiar_descripcion,
        crear_producto,
        agregar_tamano,
        cambiar_foto_producto,
        ultimos_cambios_carta,
        deshacer_cambio_carta,
    ]


def _quitar_creado(registro):
    """Borra un producto o un tamaño creado por chat, si nadie lo tocó ni lo
    vendió. Devuelve el error para el modelo, o None si se borró."""
    from apps.orders.models import OrderItem

    if registro.kind == CatalogChange.Kind.PRODUCT_CREATED:
        objeto = Product.objects.select_for_update().filter(pk=registro.product_id).first()
        vendido = OrderItem.objects.filter(product_variant__product_id=registro.product_id)
    else:
        objeto = ProductVariant.objects.select_for_update().filter(pk=registro.variant_id).first()
        vendido = OrderItem.objects.filter(product_variant_id=registro.variant_id)
    if objeto is None:
        return "Eso ya no existe en la carta."
    if vendido.exists():
        return (
            f"{registro.label} ya tiene pedidos, así que no se puede quitar. Si quiere que no "
            "salga más, apágalo."
        )
    tocado = objeto.updated_at != registro.target_updated_at
    if registro.kind == CatalogChange.Kind.PRODUCT_CREATED:
        # Cambiarle el precio o el nombre a un tamaño no toca el updated_at del
        # producto: se miran también sus tamaños, creados antes del registro.
        # Bloqueados (después del producto, como en renombrar) para que un
        # cambio de precio al tiempo no se cuele entre la revisión y el borrado.
        tamanos = list(
            ProductVariant.objects.select_for_update()
            .filter(product_id=objeto.pk)
            .order_by("pk")
        )
        tocado = tocado or any(v.updated_at > registro.created_at for v in tamanos)
    if tocado or _dependientes(objeto):
        return (
            f"{registro.label} cambió o se le agregó algo después de crearlo, así que no lo "
            "quité. Si no lo quiere, apágalo o bórralo desde el panel."
        )
    objeto.delete()
    return None


def _dependientes(objeto):
    """Lo que, aparte de sus tamaños y la bitácora, colgaría de este producto o
    tamaño y se iría (o quedaría huérfano) al borrarlo: opciones, recetas,
    insumos, apuestas... Lo que se agregó desde el panel no se borra por chat."""
    from django.db.models.deletion import Collector, ProtectedError

    propios = {Product, ProductVariant, CatalogChange}
    collector = Collector(using="default")
    try:
        collector.collect([objeto])
    except ProtectedError:
        return True
    if any(model not in propios and objs for model, objs in collector.data.items()):
        return True
    if any(qs.model not in propios and qs.exists() for qs in collector.fast_deletes):
        return True
    for (field, _), destinos in collector.field_updates.items():
        if field.model in propios:
            continue
        for destino in destinos:
            if hasattr(destino, "exists") and not destino.exists():
                continue
            return True
    return False


def _nombre_de(cambio):
    """Lo que se cambió; los cambios de antes de `label` lo sacan del objeto."""
    if cambio.label:
        return cambio.label
    objeto = cambio.variant or cambio.product or cambio.category
    return _etiqueta(objeto) if objeto else "algo de la carta"


def _describir(cambio, deshecho=False):
    nombre = _nombre_de(cambio)
    kind = CatalogChange.Kind
    if cambio.kind == kind.PRODUCT_CREATED:
        return f"se quitó {nombre}" if deshecho else f"se creó {nombre}"
    if cambio.kind == kind.VARIANT_CREATED:
        return f"se quitó el tamaño {nombre}" if deshecho else f"tamaño nuevo {nombre}"
    if cambio.kind == kind.PRODUCT_IMAGE:
        if deshecho:
            return f"{nombre} volvió a su foto anterior" if cambio.before else f"{nombre} quedó sin foto"
        return f"foto nueva de {nombre}"
    if cambio.kind == kind.VARIANT_PRICE:
        antes, despues = _cop(Decimal(cambio.before)), _cop(Decimal(cambio.after))
        return f"{nombre} volvió a {antes}" if deshecho else f"{nombre} de {antes} a {despues}"
    if cambio.kind in (kind.PRODUCT_NAME, kind.CATEGORY_NAME, kind.VARIANT_NAME):
        if deshecho:
            return f"volvió a llamarse {cambio.before}"
        return f"{cambio.before} pasó a llamarse {cambio.after}"
    if cambio.kind == kind.PRODUCT_DESCRIPTION:
        return f"{nombre} volvió a su descripción anterior" if deshecho else f"descripción nueva de {nombre}"
    que = "categoría " if cambio.kind == kind.CATEGORY_ACTIVE else ""
    valor = cambio.before if deshecho else cambio.after
    return f"{que}{nombre} {'quedó ' if deshecho else ''}{_estado(valor == 'True')}"
