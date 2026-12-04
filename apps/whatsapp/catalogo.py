"""La carta por WhatsApp: el dueño apaga y prende productos y categorías y les
cambia la foto a los productos.

Solo para los números de `AgentSettings.owner_phones`. Es el mismo cambio que
hacer clic en "activo" o subir la foto desde el panel: lo apagado deja de salir
en la carta y Frosty deja de venderlo en el mismo instante (sus tools filtran
por `is_active`, también de la categoría).

Lo que NO se hace por chat: precios, nombres, crear o borrar productos. Eso
toca dinero o necesita ver el producto completo, y sigue en el panel.

Cada cambio queda en `CatalogChange` con lo que había antes, para deshacerlo
sin que el modelo tenga que recordar el estado anterior ni una URL.
"""

import io
import logging
import uuid
from datetime import timedelta
from difflib import SequenceMatcher

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone
from langchain_core.tools import tool

from apps.products.models import Category, Product
from apps.search import matches_search, normalize_text

from .models import CatalogChange, StickerDraft

logger = logging.getLogger(__name__)

# Tools que escriben (ver agent.MUTATING_TOOLS): rehacer el turno no las
# desharía y la foto quedaría subida dos veces.
MUTATING = {
    "activar_producto",
    "activar_categoria",
    "cambiar_foto_producto",
    "deshacer_cambio_carta",
}

# La foto pendiente sirve si llegó hace poco. La de hace dos horas casi seguro
# era para otra cosa (un sticker que no guardó, una factura).
FOTO_VIGENTE = timedelta(minutes=30)

# Lado más largo de la foto que se sube. La carta las muestra en tarjetas de
# celular; una foto de 4000 px solo hace lenta la página.
LADO_MAXIMO = 1600

VENTANA_DESHACER = timedelta(days=7)

PROMPT = """

LA CARTA POR CHAT: él puede apagar y prender productos y categorías y cambiarle la \
foto a un producto. Es lo mismo que hacerlo en el panel: lo apagado deja de salir en \
la carta y tú dejas de venderlo en ese instante.
- Primero busca con buscar_en_carta y usa el id que te devuelve. Si hay varios \
parecidos (dos limonadas, una en cada negocio) y no sabes cuál es, pregunta cuál, \
listando las opciones.
- Apagar o prender un producto (activar_producto) o una categoría completa \
(activar_categoria): si te lo pidió claro, hazlo de una y confírmaselo en una línea con \
lo que te devuelva la tool. "Ya no hay mango" es apagar el producto, no la categoría. \
Apagar una categoría oculta TODOS sus productos: si dijo un nombre que es a la vez \
categoría y producto, pregunta cuál de los dos.
- Foto (cambiar_foto_producto): usa la ÚLTIMA imagen que te mandó. Si la mandó \
diciendo de qué producto es ("esta es la nueva del mango biche"), cámbiala de una. Si \
mandó una imagen sin decir para qué, pregúntale si es para un producto, un sticker\
{o_factura}.
- Deshacer: ultimos_cambios_carta y deshacer_cambio_carta (hasta 7 días). Sirve \
también para volver a la foto de antes.
- Precios, nombres, crear o borrar productos NO se hacen por chat: dile que eso es \
desde el panel (/productos)."""


def build_prompt(keeps_books=False):
    return PROMPT.format(o_factura=" o una factura para anotar" if keeps_books else "")


def _estado(activo):
    return "activo" if activo else "APAGADO"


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


def build_catalog_tools(contact):
    """Las tools de la carta, atadas al contacto (el dueño) que escribe."""

    @tool
    def buscar_en_carta(texto: str) -> str:
        """Busca productos y categorías de la carta por nombre, INCLUIDOS los
        apagados, con su id, negocio, si están activos y si tienen foto.

        Args:
            texto: cómo lo dijo el dueño ("mango", "micheladas", "salchipapa")
        """
        consulta = (texto or "").strip()
        if not consulta:
            return "Dime qué buscar."
        categorias = list(Category.objects.select_related("business"))
        productos = list(Product.objects.select_related("category", "business"))
        cats = _buscar(categorias, consulta, lambda c: c.name)[:6]
        prods = _buscar(productos, consulta, lambda p: p.name)[:12]
        if not cats and not prods:
            return f"No hay nada en la carta parecido a '{consulta}'."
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
            lineas.append(
                f"- PRODUCTO id {producto.pk}: {producto.name} ({producto.category.name}, "
                f"{producto.business.name}) · {_estado(producto.is_active)} · {', '.join(extra)}"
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
            producto.is_active = activo
            producto.save(update_fields=["is_active", "updated_at"])
            cambio = CatalogChange.objects.create(
                contact=contact,
                kind=CatalogChange.Kind.PRODUCT_ACTIVE,
                product=producto,
                before=str(not activo),
                after=str(activo),
                target_updated_at=producto.updated_at,
            )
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
            categoria = (
                Category.objects.select_for_update().filter(pk=categoria_id).first()
            )
            if categoria is None:
                return "Esa categoría no existe. Búscala con buscar_en_carta."
            if categoria.is_active == activo:
                return f"La categoría {categoria.name} ya estaba {_estado(activo)}. No cambié nada."
            categoria.is_active = activo
            categoria.save(update_fields=["is_active", "updated_at"])
            cambio = CatalogChange.objects.create(
                contact=contact,
                kind=CatalogChange.Kind.CATEGORY_ACTIVE,
                category=categoria,
                before=str(not activo),
                after=str(activo),
                target_updated_at=categoria.updated_at,
            )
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
            anterior = producto.image_url
            producto.image_url = url
            producto.save(update_fields=["image_url", "updated_at"])
            cambio = CatalogChange.objects.create(
                contact=contact,
                kind=CatalogChange.Kind.PRODUCT_IMAGE,
                product=producto,
                before=anterior,
                after=url,
                target_updated_at=producto.updated_at,
            )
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
            .select_related("product", "category")
            .order_by("-created_at")[:15]
        )
        if not cambios:
            return "No ha cambiado nada de la carta por chat en los últimos 7 días."
        lineas = []
        for cambio in cambios:
            cuando = timezone.localtime(cambio.created_at).strftime("%d/%m %H:%M")
            lineas.append(f"- cambio {cambio.pk} · {cuando} · {_describir(cambio)}"
                          f"{' [DESHECHO]' if cambio.reverted_at else ''}")
        return "\n".join(lineas)

    @tool
    def deshacer_cambio_carta(cambio: int) -> str:
        """Devuelve un producto o una categoría a como estaba antes de un cambio
        hecho por chat (también la foto anterior). Solo cuando el dueño lo pide.

        Args:
            cambio: el número de cambio (sale al hacerlo o de ultimos_cambios_carta)
        """
        with transaction.atomic():
            registro = (
                CatalogChange.objects.select_for_update()
                .filter(pk=cambio, contact=contact)
                .first()
            )
            if registro is None:
                return "Ese cambio no existe o no lo hizo él. Revisa con ultimos_cambios_carta."
            if registro.reverted_at:
                return "Ese cambio ya estaba deshecho."
            if timezone.now() - registro.created_at > VENTANA_DESHACER:
                return "Ese cambio tiene más de 7 días: se corrige desde el panel."
            if registro.kind == CatalogChange.Kind.CATEGORY_ACTIVE:
                objeto = Category.objects.select_for_update().filter(pk=registro.category_id).first()
                campo = "is_active"
            else:
                objeto = Product.objects.select_for_update().filter(pk=registro.product_id).first()
                campo = (
                    "image_url" if registro.kind == CatalogChange.Kind.PRODUCT_IMAGE else "is_active"
                )
            if objeto is None:
                return "Eso ya no existe en la carta."
            actual = getattr(objeto, campo)
            if str(actual) != registro.after or objeto.updated_at != registro.target_updated_at:
                # Alguien lo tocó después (otro cambio por chat, un deshacer o el
                # panel): devolverlo a lo de antes pisaría eso sin que nadie lo
                # sepa. Comparar solo el valor no basta: apagar, prender y volver
                # a apagar deja el mismo valor que el primer cambio.
                return (
                    f"{objeto.name} cambió otra vez después de eso, así que no lo toqué. "
                    "Dile cómo está ahora y pregúntale qué quiere."
                )
            valor = registro.before if campo == "image_url" else registro.before == "True"
            setattr(objeto, campo, valor)
            objeto.save(update_fields=[campo, "updated_at"])
            registro.reverted_at = timezone.now()
            registro.save(update_fields=["reverted_at"])
        return f"Deshecho: {_describir(registro, deshecho=True)}."

    return [
        buscar_en_carta,
        activar_producto,
        activar_categoria,
        cambiar_foto_producto,
        ultimos_cambios_carta,
        deshacer_cambio_carta,
    ]


def _describir(cambio, deshecho=False):
    if cambio.kind == CatalogChange.Kind.PRODUCT_IMAGE:
        nombre = cambio.product.name if cambio.product else "producto borrado"
        if deshecho:
            return f"{nombre} volvió a su foto anterior" if cambio.before else f"{nombre} quedó sin foto"
        return f"foto nueva de {nombre}"
    objeto = cambio.category if cambio.kind == CatalogChange.Kind.CATEGORY_ACTIVE else cambio.product
    que = "categoría " if cambio.kind == CatalogChange.Kind.CATEGORY_ACTIVE else ""
    nombre = objeto.name if objeto else "borrado"
    valor = cambio.before if deshecho else cambio.after
    return f"{que}{nombre} {'quedó' if deshecho else ''} {_estado(valor == 'True')}".replace("  ", " ")
