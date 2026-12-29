"""La carta por WhatsApp: el dueño apaga, prende y cambia fotos (catalogo.py)."""

import io
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from apps.business.models import Business
from apps.products.models import Category, Product, ProductVariant

from apps.whatsapp.agente.turno import MUTATING_TOOLS, build_system_prompt
from apps.whatsapp.agente.equipo.catalogo import MUTATING, _foto_jpeg
from apps.whatsapp.models import AgentSettings, CatalogChange, StickerDraft, WhatsAppContact
from apps.whatsapp.agente.clientes.tools import TurnContext, build_tools

JAIME = "573164277879"
SOCIO = "573182371257"
EMPLEADA = "573001112233"
CLIENTE = "573009998877"

PROPIAS = {
    "buscar_en_carta",
    "activar_tamano",
    "cambiar_precio",
    "renombrar",
    "cambiar_descripcion",
    "crear_producto",
    "agregar_tamano",
    "activar_producto",
    "activar_categoria",
    "cambiar_foto_producto",
    "ultimos_cambios_carta",
    "deshacer_cambio_carta",
}


def _jpeg(size=(3000, 2000), color=(200, 30, 30)):
    salida = io.BytesIO()
    Image.new("RGB", size, color).save(salida, format="JPEG")
    return salida.getvalue()


class CatalogoBase(TestCase):
    def setUp(self):
        self.frostbyte, _ = Business.objects.get_or_create(
            slug="frostbyte", defaults={"name": "Frostbyte"}
        )
        self.food, _ = Business.objects.get_or_create(
            slug="frostbyte-food", defaults={"name": "Frostbyte Food"}
        )
        self.granizados = Category.objects.create(name="Granizados", business=self.frostbyte)
        self.limonadas = Category.objects.create(name="Limonadas", business=self.food)
        self.mango = Product.objects.create(
            name="Mango Biche", description="x", category=self.granizados,
            image_url="https://r2.example/vieja.png",
        )
        ProductVariant.objects.create(product=self.mango, name="Grande", sku="MB-G", price=12000)
        self.maracuya = Product.objects.create(
            name="Maracuyá", description="x", category=self.granizados
        )
        ProductVariant.objects.create(product=self.maracuya, name="Grande", sku="MA-G", price=12000)
        self.limonada = Product.objects.create(
            name="Limonada de Coco", description="x", category=self.limonadas
        )
        config = AgentSettings.load()
        config.owner_phones = f"{JAIME},{SOCIO}"
        config.bookkeeping_phones = f"{JAIME},{EMPLEADA}"
        config.save()
        self.jaime = WhatsAppContact.objects.create(phone=JAIME)
        self.socio = WhatsAppContact.objects.create(phone=SOCIO)
        self.empleada = WhatsAppContact.objects.create(phone=EMPLEADA)
        self.cliente = WhatsAppContact.objects.create(phone=CLIENTE)
        self.turn = TurnContext(phone_number_id="pn1", message_id="wamid.1")

    def _tools(self, contact=None):
        return {t.name: t for t in build_tools(contact or self.jaime, self.turn)}

    def _call(self, herramienta, /, contact=None, **args):
        return self._tools(contact)[herramienta].invoke(args)


class PermisoTests(CatalogoBase):
    def test_solo_los_duenos_ven_las_tools(self):
        self.assertTrue(PROPIAS <= set(self._tools(self.jaime)))
        self.assertTrue(PROPIAS <= set(self._tools(self.socio)))
        self.assertFalse(PROPIAS & set(self._tools(self.empleada)))
        self.assertFalse(PROPIAS & set(self._tools(self.cliente)))

    def test_el_prompt_va_solo_al_dueno(self):
        self.assertIn("LA CARTA POR CHAT", build_system_prompt(self.jaime, self.turn))
        self.assertNotIn("LA CARTA POR CHAT", build_system_prompt(self.cliente, self.turn))
        self.assertNotIn("LA CARTA POR CHAT", build_system_prompt(self.empleada, self.turn))

    def test_el_prompt_menciona_la_factura_solo_si_anota_gastos(self):
        self.assertIn("o una factura para anotar", build_system_prompt(self.jaime, self.turn))
        self.assertNotIn("o una factura para anotar", build_system_prompt(self.socio, self.turn))

    def test_las_tools_que_escriben_no_se_rehacen(self):
        self.assertTrue(MUTATING <= MUTATING_TOOLS)


class BuscarTests(CatalogoBase):
    def test_encuentra_apagados_y_sin_tildes(self):
        self.maracuya.is_active = False
        self.maracuya.save()
        salida = self._call("buscar_en_carta", texto="maracuya")
        self.assertIn(f"PRODUCTO id {self.maracuya.pk}: Maracuyá", salida)
        self.assertIn("APAGADO", salida)

    def test_categorias_con_conteo(self):
        salida = self._call("buscar_en_carta", texto="granizados")
        self.assertIn(f"CATEGORÍA id {self.granizados.pk}: Granizados", salida)
        self.assertIn("2 de 2 productos activos", salida)

    def test_avisa_si_la_categoria_esta_apagada(self):
        self.granizados.is_active = False
        self.granizados.save()
        salida = self._call("buscar_en_carta", texto="mango")
        self.assertIn("su categoría Granizados está APAGADA", salida)

    def test_nada_parecido(self):
        self.assertIn("No hay nada", self._call("buscar_en_carta", texto="hamburguesa doble"))


class ActivarTests(CatalogoBase):
    def test_apaga_y_prende_un_producto(self):
        salida = self._call("activar_producto", producto_id=self.mango.pk, activo=False)
        self.mango.refresh_from_db()
        self.assertFalse(self.mango.is_active)
        self.assertIn("APAGADO", salida)
        cambio = CatalogChange.objects.get()
        self.assertEqual((cambio.before, cambio.after), ("True", "False"))
        self.assertEqual(cambio.contact, self.jaime)

        self._call("activar_producto", producto_id=self.mango.pk, activo=True)
        self.mango.refresh_from_db()
        self.assertTrue(self.mango.is_active)

    def test_lo_que_ya_estaba_no_se_registra(self):
        salida = self._call("activar_producto", producto_id=self.mango.pk, activo=True)
        self.assertIn("ya estaba", salida)
        self.assertFalse(CatalogChange.objects.exists())

    def test_avisa_si_prende_un_producto_de_categoria_apagada_o_sin_tamanos(self):
        self.granizados.is_active = False
        self.granizados.save()
        self.limonada.is_active = False
        self.limonada.save()
        self.mango.is_active = False
        self.mango.save()
        salida = self._call("activar_producto", producto_id=self.mango.pk, activo=True)
        self.assertIn("categoría Granizados está apagada", salida)
        salida = self._call("activar_producto", producto_id=self.limonada.pk, activo=True)
        self.assertIn("ningún tamaño activo", salida)

    def test_apagar_una_categoria_dice_cuantos_oculta(self):
        salida = self._call("activar_categoria", categoria_id=self.granizados.pk, activo=False)
        self.granizados.refresh_from_db()
        self.assertFalse(self.granizados.is_active)
        self.assertIn("se ocultaron sus 2 productos activos", salida)

    def test_apagado_frosty_deja_de_venderlo(self):
        """Apagado por chat, a un cliente se le dice que hoy no hay."""
        self._call("activar_producto", producto_id=self.mango.pk, activo=False)
        menu = self._call("buscar_producto", contact=self.cliente, texto="mango biche")
        self.assertIn("HOY no está disponible", menu)

    def test_con_la_categoria_apagada_no_se_cotiza_aunque_ya_tenga_el_id(self):
        """El cliente vio el menú antes de que el dueño apagara la categoría."""
        variante = self.mango.variants.get()
        self._call("activar_categoria", categoria_id=self.granizados.pk, activo=False)
        items = [{"variante_id": variante.pk, "cantidad": 1, "notas": ""}]
        salida = self._call("cotizar_pedido", contact=self.cliente, items=items, piso=2)
        self.assertIn("ERROR", salida)

    def test_ids_que_no_existen(self):
        self.assertIn("no existe", self._call("activar_producto", producto_id=99999, activo=False))
        self.assertIn("no existe", self._call("activar_categoria", categoria_id=99999, activo=False))


@override_settings(R2_BUCKET_NAME="bucket")
class FotoTests(CatalogoBase):
    def _foto(self, contact=None, kind=StickerDraft.Kind.IMAGE, data=None):
        return StickerDraft.keep(contact or self.jaime, kind, data or _jpeg(), "image/jpeg")

    @patch("apps.whatsapp.agente.equipo.catalogo._subir_foto", return_value="https://r2.example/nueva.jpg")
    def test_cambia_la_foto_y_guarda_la_anterior(self, subir):
        self._foto()
        salida = self._call("cambiar_foto_producto", producto_id=self.mango.pk)
        self.mango.refresh_from_db()
        self.assertEqual(self.mango.image_url, "https://r2.example/nueva.jpg")
        self.assertIn("foto nueva", salida)
        cambio = CatalogChange.objects.get()
        self.assertEqual(cambio.before, "https://r2.example/vieja.png")
        self.assertFalse(StickerDraft.objects.exists(), "la foto pendiente se consume")
        subir.assert_called_once()

    @patch("apps.whatsapp.agente.equipo.catalogo._subir_foto")
    def test_sin_foto_vieja_o_que_no_es_imagen(self, subir):
        self.assertIn("No tengo ninguna foto", self._call("cambiar_foto_producto", producto_id=self.mango.pk))
        self._foto(kind=StickerDraft.Kind.STICKER)
        self.assertIn("No tengo ninguna foto", self._call("cambiar_foto_producto", producto_id=self.mango.pk))
        self._foto()
        StickerDraft.objects.update(created_at=timezone.now() - timedelta(hours=1))
        self.assertIn("más de 30 minutos", self._call("cambiar_foto_producto", producto_id=self.mango.pk))
        subir.assert_not_called()

    @patch("apps.whatsapp.agente.equipo.catalogo._subir_foto", side_effect=RuntimeError("r2 caído"))
    def test_si_falla_la_subida_no_toca_nada(self, subir):
        self._foto()
        salida = self._call("cambiar_foto_producto", producto_id=self.mango.pk)
        self.assertIn("No se pudo subir", salida)
        self.mango.refresh_from_db()
        self.assertEqual(self.mango.image_url, "https://r2.example/vieja.png")
        self.assertTrue(StickerDraft.objects.exists(), "la foto sigue para reintentar")

    @patch("apps.whatsapp.agente.equipo.catalogo._subir_foto", return_value="https://r2.example/nueva.jpg")
    def test_la_foto_de_otro_dueno_no_sirve(self, subir):
        self._foto(contact=self.socio)
        self.assertIn("No tengo ninguna foto", self._call("cambiar_foto_producto", producto_id=self.mango.pk))

    def test_la_foto_se_achica_y_va_en_jpeg(self):
        data, content_type, ext = _foto_jpeg(_jpeg(size=(4000, 3000)))
        self.assertEqual((content_type, ext), ("image/jpeg", "jpg"))
        with Image.open(io.BytesIO(data)) as imagen:
            self.assertEqual(max(imagen.size), 1600)

    def test_con_transparencia_queda_en_png(self):
        salida = io.BytesIO()
        Image.new("RGBA", (100, 100), (0, 0, 0, 0)).save(salida, format="PNG")
        _, content_type, _ = _foto_jpeg(salida.getvalue())
        self.assertEqual(content_type, "image/png")


class DeshacerTests(CatalogoBase):
    def test_deshace_un_apagado(self):
        self._call("activar_producto", producto_id=self.mango.pk, activo=False)
        cambio = CatalogChange.objects.get()
        self.assertIn(f"cambio {cambio.pk}", self._call("ultimos_cambios_carta"))
        salida = self._call("deshacer_cambio_carta", cambio=cambio.pk)
        self.mango.refresh_from_db()
        self.assertTrue(self.mango.is_active)
        self.assertIn("Deshecho", salida)
        self.assertIn("ya estaba deshecho", self._call("deshacer_cambio_carta", cambio=cambio.pk))

    def test_deshace_una_categoria(self):
        self._call("activar_categoria", categoria_id=self.granizados.pk, activo=False)
        self._call("deshacer_cambio_carta", cambio=CatalogChange.objects.get().pk)
        self.granizados.refresh_from_db()
        self.assertTrue(self.granizados.is_active)

    @override_settings(R2_BUCKET_NAME="bucket")
    @patch("apps.whatsapp.agente.equipo.catalogo._subir_foto", return_value="https://r2.example/nueva.jpg")
    def test_vuelve_a_la_foto_anterior(self, subir):
        StickerDraft.keep(self.jaime, StickerDraft.Kind.IMAGE, _jpeg(), "image/jpeg")
        self._call("cambiar_foto_producto", producto_id=self.mango.pk)
        salida = self._call("deshacer_cambio_carta", cambio=CatalogChange.objects.get().pk)
        self.mango.refresh_from_db()
        self.assertEqual(self.mango.image_url, "https://r2.example/vieja.png")
        self.assertIn("foto anterior", salida)

    def test_no_pisa_un_cambio_posterior(self):
        """Si después lo prendieron desde el panel, deshacer no lo vuelve a apagar... ni a prender."""
        self._call("activar_producto", producto_id=self.mango.pk, activo=False)
        cambio = CatalogChange.objects.get()
        Product.objects.filter(pk=self.mango.pk).update(is_active=True)
        salida = self._call("deshacer_cambio_carta", cambio=cambio.pk)
        self.assertIn("cambió otra vez", salida)
        cambio.refresh_from_db()
        self.assertIsNone(cambio.reverted_at)

    def test_solo_los_cambios_propios_y_recientes(self):
        self._call("activar_producto", producto_id=self.mango.pk, activo=False)
        cambio = CatalogChange.objects.get()
        self.assertIn("no lo hizo él", self._call("deshacer_cambio_carta", contact=self.socio, cambio=cambio.pk))
        CatalogChange.objects.update(created_at=timezone.now() - timedelta(days=8))
        self.assertIn("más de 7 días", self._call("deshacer_cambio_carta", cambio=cambio.pk))

    def test_apagar_prender_apagar_no_deja_deshacer_el_primero(self):
        """El valor coincide con el del cambio 1, pero hubo decisiones después."""
        for activo in (False, True, False):
            self._call("activar_producto", producto_id=self.mango.pk, activo=activo)
        primero = CatalogChange.objects.order_by("created_at", "pk").first()
        salida = self._call("deshacer_cambio_carta", cambio=primero.pk)
        self.assertIn("cambió otra vez", salida)
        self.mango.refresh_from_db()
        self.assertFalse(self.mango.is_active)

    def test_lo_tocaron_en_el_panel_aunque_sea_otra_cosa(self):
        self._call("activar_producto", producto_id=self.mango.pk, activo=False)
        self.mango.refresh_from_db()
        self.mango.description = "nueva descripción"
        self.mango.save()
        salida = self._call("deshacer_cambio_carta", cambio=CatalogChange.objects.get().pk)
        self.assertIn("cambió otra vez", salida)

    def test_deshacer_el_ultimo_de_una_serie_si_funciona(self):
        self._call("activar_producto", producto_id=self.mango.pk, activo=False)
        self._call("activar_producto", producto_id=self.mango.pk, activo=True)
        ultimo = CatalogChange.objects.order_by("-created_at", "-pk").first()
        self.assertIn("Deshecho", self._call("deshacer_cambio_carta", cambio=ultimo.pk))
        self.mango.refresh_from_db()
        self.assertFalse(self.mango.is_active)


class PrecioTests(CatalogoBase):
    def _grande(self):
        return self.mango.variants.get()

    def test_buscar_muestra_los_tamanos_con_precio(self):
        salida = self._call("buscar_en_carta", texto="mango")
        self.assertIn(f"Grande $12.000 (tamaño id {self._grande().pk})", salida)

    def test_cambia_el_precio_y_se_deshace(self):
        salida = self._call("cambiar_precio", tamano_id=self._grande().pk, precio=15000)
        self.assertIn("de $12.000 a $15.000", salida)
        self.assertEqual(self._grande().price, 15000)
        cambio = CatalogChange.objects.get()
        self.assertEqual((cambio.before, cambio.after), ("12000.00", "15000.00"))
        self.assertIn("de $12.000 a $15.000", self._call("ultimos_cambios_carta"))
        self.assertIn("volvió a $12.000", self._call("deshacer_cambio_carta", cambio=cambio.pk))
        self.assertEqual(self._grande().price, 12000)

    def test_un_precio_sin_miles_se_pregunta(self):
        salida = self._call("cambiar_precio", tamano_id=self._grande().pk, precio=15)
        self.assertIn("$15.000", salida)
        self.assertEqual(self._grande().price, 12000)
        self.assertIn("sobra un cero", self._call("cambiar_precio", tamano_id=self._grande().pk, precio=12_000_000))

    def test_un_cambio_grande_pide_confirmacion(self):
        salida = self._call("cambiar_precio", tamano_id=self._grande().pk, precio=25000)
        self.assertIn("cambio grande", salida)
        self.assertEqual(self._grande().price, 12000)
        self._call("cambiar_precio", tamano_id=self._grande().pk, precio=25000, confirmar_cambio_grande=True)
        self.assertEqual(self._grande().price, 25000)

    def test_el_pedido_nuevo_cobra_el_precio_nuevo(self):
        self._call("cambiar_precio", tamano_id=self._grande().pk, precio=14000)
        items = [{"variante_id": self._grande().pk, "cantidad": 1, "notas": ""}]
        salida = self._call("cotizar_pedido", contact=self.cliente, items=items, piso=2)
        self.assertIn("$14.000", salida)

    def test_apagar_un_tamano(self):
        salida = self._call("activar_tamano", tamano_id=self._grande().pk, activo=False)
        self.assertIn("APAGADO", salida)
        self.assertIn("ningún tamaño activo", salida)
        self.assertFalse(self._grande().is_active)


class NombreTests(CatalogoBase):
    def test_renombra_producto_categoria_y_tamano(self):
        self._call("renombrar", tipo="producto", id=self.mango.pk, nombre="Mango  Biche Picante")
        self._call("renombrar", tipo="categoría", id=self.granizados.pk, nombre="Granizados Clásicos")
        self._call("renombrar", tipo="tamaño", id=self.mango.variants.get().pk, nombre="Jumbo")
        self.mango.refresh_from_db()
        self.granizados.refresh_from_db()
        self.assertEqual(self.mango.name, "Mango Biche Picante")
        self.assertEqual(self.granizados.name, "Granizados Clásicos")
        self.assertEqual(self.mango.variants.get().name, "Jumbo")
        slug = self.mango.slug
        self.assertEqual(Product.objects.get(pk=self.mango.pk).slug, slug, "el enlace no cambia")

    def test_no_repite_nombres_del_mismo_negocio(self):
        salida = self._call("renombrar", tipo="producto", id=self.mango.pk, nombre="maracuya")
        self.assertIn("Ya hay otro", salida)
        # En otro negocio sí puede llamarse igual
        salida = self._call("renombrar", tipo="producto", id=self.limonada.pk, nombre="Maracuyá")
        self.assertIn("ahora se llama", salida)

    def test_deshacer_el_nombre(self):
        self._call("renombrar", tipo="producto", id=self.mango.pk, nombre="Mango Viche")
        salida = self._call("deshacer_cambio_carta", cambio=CatalogChange.objects.get().pk)
        self.mango.refresh_from_db()
        self.assertEqual(self.mango.name, "Mango Biche")
        self.assertIn("volvió a llamarse Mango Biche", salida)

    def test_deshacer_no_repite_un_nombre_que_ya_tomaron(self):
        self._call("renombrar", tipo="producto", id=self.mango.pk, nombre="Mango Nuevo")
        primero = CatalogChange.objects.get()
        self._call("renombrar", tipo="producto", id=self.maracuya.pk, nombre="Mango Biche")
        salida = self._call("deshacer_cambio_carta", cambio=primero.pk)
        self.assertIn("ahora lo tiene otro", salida)
        self.mango.refresh_from_db()
        self.assertEqual(self.mango.name, "Mango Nuevo")

    def test_descripcion(self):
        self._call("cambiar_descripcion", producto_id=self.mango.pk, descripcion="Mango verde con sal y limón")
        self.mango.refresh_from_db()
        self.assertEqual(self.mango.description, "Mango verde con sal y limón")

    def test_tipo_invalido(self):
        self.assertIn("El tipo", self._call("renombrar", tipo="negocio", id=1, nombre="X"))


class CrearTests(CatalogoBase):
    def _crear(self, **kwargs):
        args = {
            "categoria_id": self.granizados.pk,
            "nombre": "Lulo Loco",
            "descripcion": "Granizado de lulo con un toque de limón",
            "tamanos": [{"nombre": "Grande", "precio": 13000}, {"nombre": "Personal", "precio": 9000}],
            **kwargs,
        }
        return self._call("crear_producto", **args)

    def test_crea_el_producto_con_sus_tamanos(self):
        salida = self._crear()
        producto = Product.objects.get(name="Lulo Loco")
        self.assertIn("Ya sale en la carta", salida)
        self.assertEqual(producto.business, self.frostbyte)
        self.assertTrue(producto.is_active)
        variantes = {v.name: (v.price, v.is_default) for v in producto.variants.all()}
        self.assertEqual(variantes, {"Grande": (13000, True), "Personal": (9000, False)})
        menu = self._call("buscar_producto", contact=self.cliente, texto="lulo loco")
        self.assertIn("Lulo Loco", menu)

    def test_no_crea_repetidos_ni_precios_raros(self):
        self.assertIn("Ya existe", self._crear(nombre="mango biche"))
        self.assertIn("demasiado bajo", self._crear(tamanos=[{"nombre": "Grande", "precio": 13}]))
        self.assertIn("mismo nombre", self._crear(tamanos=[{"nombre": "Grande", "precio": 13000}, {"nombre": "grande", "precio": 9000}]))
        self.assertIn("Falta al menos un tamaño", self._crear(tamanos=[]))
        self.assertIn("Falta la descripción", self._crear(descripcion=""))
        self.assertFalse(Product.objects.filter(name="Lulo Loco").exists())

    def test_proximamente(self):
        self.assertIn("Próximamente", self._crear(proximamente=True))
        self.assertTrue(Product.objects.get(name="Lulo Loco").is_coming_soon)

    def test_deshacer_quita_el_producto_recien_creado(self):
        self._crear()
        cambio = CatalogChange.objects.get()
        salida = self._call("deshacer_cambio_carta", cambio=cambio.pk)
        self.assertIn("se quitó Lulo Loco", salida)
        self.assertFalse(Product.objects.filter(name="Lulo Loco").exists())
        cambio.refresh_from_db()
        self.assertIsNotNone(cambio.reverted_at, "la bitácora sobrevive al borrado")

    def test_no_quita_lo_que_ya_cambiaron_o_vendieron(self):
        self._crear()
        creado = CatalogChange.objects.get()
        producto = Product.objects.get(name="Lulo Loco")
        self._call("cambiar_descripcion", producto_id=producto.pk, descripcion="Otra descripción distinta")
        self.assertIn("no lo quité", self._call("deshacer_cambio_carta", cambio=creado.pk))
        self.assertTrue(Product.objects.filter(pk=producto.pk).exists())

    def test_no_quita_si_cambiaron_un_tamano(self):
        """El precio de un tamaño no toca el updated_at del producto."""
        self._crear()
        creado = CatalogChange.objects.get()
        producto = Product.objects.get(name="Lulo Loco")
        grande = producto.variants.get(name="Grande")
        self._call("cambiar_precio", tamano_id=grande.pk, precio=14000)
        self.assertIn("no lo quité", self._call("deshacer_cambio_carta", cambio=creado.pk))
        self.assertTrue(Product.objects.filter(pk=producto.pk).exists())

    def test_no_quita_si_le_agregaron_un_tamano(self):
        self._crear()
        creado = CatalogChange.objects.get()
        producto = Product.objects.get(name="Lulo Loco")
        self._call("agregar_tamano", producto_id=producto.pk, nombre="Jarra", precio=30000)
        self.assertIn("no lo quité", self._call("deshacer_cambio_carta", cambio=creado.pk))

    def test_no_quita_si_el_panel_le_puso_opciones(self):
        from apps.products.models import ModifierGroup, ProductModifierGroup

        self._crear()
        creado = CatalogChange.objects.get()
        producto = Product.objects.get(name="Lulo Loco")
        grupo = ModifierGroup.objects.create(name="Toppings", business=self.frostbyte)
        ProductModifierGroup.objects.create(product=producto, group=grupo)
        self.assertIn("no lo quité", self._call("deshacer_cambio_carta", cambio=creado.pk))
        self.assertTrue(Product.objects.filter(pk=producto.pk).exists())

    def test_agregar_tamano_y_deshacerlo(self):
        salida = self._call("agregar_tamano", producto_id=self.mango.pk, nombre="Personal", precio=8000)
        self.assertIn("Personal a $8.000", salida)
        self.assertIn("ya tiene el tamaño Grande", self._call("agregar_tamano", producto_id=self.mango.pk, nombre="grande", precio=9000))
        cambio = CatalogChange.objects.get()
        self._call("deshacer_cambio_carta", cambio=cambio.pk)
        self.assertEqual(list(self.mango.variants.values_list("name", flat=True)), ["Grande"])

    def test_cambios_viejos_sin_label_se_describen(self):
        self._call("activar_producto", producto_id=self.mango.pk, activo=False)
        CatalogChange.objects.update(label="")
        self.assertIn("Mango Biche APAGADO", self._call("ultimos_cambios_carta"))
