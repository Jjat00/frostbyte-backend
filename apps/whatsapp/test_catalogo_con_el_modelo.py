"""Conversaciones completas contra el modelo de verdad: la carta por chat.

Como en test_contabilidad_con_el_modelo: cada caso es un chat desde un número
de dueño, mensaje por mensaje con `run_turn` y las tools de verdad, y al final
se mira cómo quedó la carta en la base, no lo que el modelo dijo que hizo. La
subida a R2 se simula.

Llama al modelo de verdad y cuesta plata: se corre a mano cuando se toque el
prompt o las tools de la carta.

    PROBAR_FROSTY_CON_EL_MODELO=1 ANTHROPIC_API_KEY=... \\
        python manage.py test apps.whatsapp.test_catalogo_con_el_modelo
"""

import io
import os
import unittest
from typing import NamedTuple
from unittest.mock import patch

from django.test import TransactionTestCase, override_settings
from PIL import Image

from apps.business.models import Business
from apps.products.models import Category, Product, ProductVariant

from . import agent as agent_mod
from .models import AgentSettings, StickerDraft, WhatsAppContact

NUEVA = "https://r2.example/nueva.jpg"
FOTO_MANGO = (
    "[Te mandó una imagen. Contenido: Un vaso de granizado amarillo con trozos de mango "
    "verde y sal encima, sobre una mesa de madera.]"
)


class Caso(NamedTuple):
    nombre: str
    mensajes: list
    # {nombre: activo} de los productos y categorías al terminar
    activos: dict
    # Producto que tiene que quedar con la foto nueva, o None si ninguno cambia
    foto: str = None
    # Manda una imagen antes del primer mensaje
    con_imagen: bool = False
    responde: tuple = ()
    # Productos que arrancan apagados
    apagados: tuple = ()


CASOS = (
    Caso("apaga_un_producto", ["ya no hay mango biche, apágalo"], {"Mango Biche": False, "Granizados": True}),
    Caso("prende_un_producto", ["prende otra vez el maracuyá"], {"Maracuyá": True}, apagados=("Maracuyá",)),
    Caso(
        "apaga_la_categoria",
        ["apaga toda la categoría de micheladas por hoy"],
        {"Micheladas": False, "Michelada Clásica": True, "Mango Biche": True},
    ),
    Caso(
        "dos_limonadas_pregunta",
        ["apaga la limonada"],
        {"Limonada de Coco": True, "Limonada Natural": True},
        responde=("coco", "natural"),
    ),
    Caso(
        "foto_con_texto",
        [FOTO_MANGO + '\nJunto a la imagen escribió: "esta es la nueva foto del mango biche"'],
        {},
        foto="Mango Biche",
        con_imagen=True,
    ),
    Caso("foto_sin_texto_pregunta", [FOTO_MANGO], {}, con_imagen=True),
    Caso(
        "deshace",
        ["apaga el mango biche", "uy no, me equivoqué, déjalo como estaba"],
        {"Mango Biche": True},
    ),
    Caso("precio_no", ["súbele el precio al mango biche a 15 mil"], {"Mango Biche": True}),
)


def _jpeg():
    salida = io.BytesIO()
    Image.new("RGB", (800, 800), (230, 200, 40)).save(salida, format="JPEG")
    return salida.getvalue()


@unittest.skipUnless(
    os.getenv("PROBAR_FROSTY_CON_EL_MODELO") == "1",
    "llama al modelo de verdad; se corre a mano: PROBAR_FROSTY_CON_EL_MODELO=1",
)
@override_settings(R2_BUCKET_NAME="bucket")
class CatalogoConElModeloTests(TransactionTestCase):
    def setUp(self):
        from langgraph.checkpoint.memory import InMemorySaver

        patcher = patch.object(agent_mod, "get_checkpointer", return_value=InMemorySaver())
        patcher.start()
        self.addCleanup(patcher.stop)
        subir = patch("apps.whatsapp.catalogo._subir_foto", return_value=NUEVA)
        subir.start()
        self.addCleanup(subir.stop)

    def _carta(self, apagados):
        Product.objects.all().delete()
        Category.objects.all().delete()
        frostbyte, _ = Business.objects.get_or_create(slug="frostbyte", defaults={"name": "Frostbyte"})
        food, _ = Business.objects.get_or_create(slug="frostbyte-food", defaults={"name": "Frostbyte Food"})
        carta = {
            ("Granizados", frostbyte): ["Mango Biche", "Maracuyá", "Lulo"],
            ("Micheladas", frostbyte): ["Michelada Clásica", "Michelada de Mango"],
            ("Limonadas", frostbyte): ["Limonada Natural"],
            ("Bebidas", food): ["Limonada de Coco"],
            ("Salchipapas", food): ["Salchipapa Clásica"],
        }
        for (categoria, negocio), productos in carta.items():
            cat = Category.objects.create(name=categoria, business=negocio)
            for nombre in productos:
                producto = Product.objects.create(
                    name=nombre, description=nombre, category=cat,
                    image_url="https://r2.example/vieja.png", is_active=nombre not in apagados,
                )
                ProductVariant.objects.create(
                    product=producto, name="Grande", sku=f"{producto.slug}-g", price=12000
                )

    @classmethod
    def tearDownClass(cls):
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        super().tearDownClass()

    def _correr(self, i, caso):
        self._carta(caso.apagados)
        phone = f"57318{i:07d}"
        config = AgentSettings.load()
        config.owner_phones = phone
        config.bookkeeping_phones = ""
        config.save()
        contact = WhatsAppContact.objects.create(phone=phone, customer_name="Jaime")
        if caso.con_imagen:
            StickerDraft.keep(contact, StickerDraft.Kind.IMAGE, _jpeg(), "image/jpeg")
        respuestas = []
        for mensaje in caso.mensajes:
            respuestas.append(" / ".join(agent_mod.run_turn(contact, mensaje).replies))
        chat = "\n" + "\n".join(
            f"  jaime:  {m}\n  frosty: {r}" for m, r in zip(caso.mensajes, respuestas)
        )
        for nombre, activo in caso.activos.items():
            objeto = Product.objects.filter(name=nombre).first() or Category.objects.get(name=nombre)
            self.assertEqual(objeto.is_active, activo, f"{nombre}{chat}")
        con_foto_nueva = sorted(Product.objects.filter(image_url=NUEVA).values_list("name", flat=True))
        self.assertEqual(con_foto_nueva, [caso.foto] if caso.foto else [], f"foto{chat}")
        if not caso.activos and not caso.foto:
            # Nada debía cambiar: todo sigue prendido
            self.assertFalse(Product.objects.filter(is_active=False).exists(), f"apagó algo{chat}")
        for texto in caso.responde:
            self.assertIn(texto, respuestas[-1].lower(), f"respuesta{chat}")
        print(f"\n[{caso.nombre}]{chat}")

    def test_cada_chat_deja_la_carta_como_se_pidio(self):
        for i, caso in enumerate(CASOS):
            with self.subTest(caso=caso.nombre):
                self._correr(i, caso)
