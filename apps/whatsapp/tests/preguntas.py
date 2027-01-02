"""Las preguntas que el dueño podría hacerle a Frosty, con su respuesta.

Un negocio de mentira pequeño, con cifras que se pueden sumar a mano, y una
lista de preguntas. De cada una: cómo la escribiría, qué área la contesta, una
consulta que trae el dato y qué tiene que aparecer en la respuesta. La usan:

- test_preguntas: que el dato se puede consultar. Sin modelo, corre siempre.
- test_preguntas_con_el_modelo: que Frosty llega solo a esa respuesta.

Para añadir una pregunta (por ejemplo, una real que no supo contestar), una
línea en PREGUNTAS y, si hace falta, el dato en `sembrar`.
"""

from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import NamedTuple

from django.utils import timezone

from apps.accounts.models import User
from apps.business.models import Business
from apps.expenses.models import ExpenseCategory, OperationalExpense, RecurringExpenseTemplate
from apps.feedback.models import Feedback
from apps.inventory.models import (
    PurchaseOrder,
    PurchaseOrderItem,
    RawMaterial,
    Recipe,
    UnitOfMeasure,
)
from apps.music.models import SongRequest
from apps.orders.models import Order, OrderItem, StoreSettings, Table
from apps.products.models import Category, Product, ProductVariant
from apps.recetarios.models import RecipeBook, RecipeBookIngredient
from apps.reservations.models import Reservation
from apps.sanidad.models import EquipoFrio, RegistroTemperatura
from apps.whatsapp.models import ChatMessage, WhatsAppContact

CARTA = {
    "Granizados": (
        ("Mango Biche", 9000, "Mango verde con sal y limón.", True),
        ("Venom", 15000, "Granizado oscuro con alcohol, intenso.", True),
        ("Volcán", 16000, "Granizado de maracuyá con aguardiente.", True),
        # Ni el nombre ni la descripción lo dicen: solo la receta
        ("Atardecer", 14000, "Naranja y granadina en capas.", True),
        ("Pecera", 30000, "Un festín frutal sin alcohol para compartir.", True),
        ("Lulo", 9000, "Lulo ácido y helado.", False),
    ),
    "Malteadas": (
        ("Malteada de Oreo", 13000, "Helado de vainilla, leche y galleta.", True),
        ("Malteada de Fresa", 12000, "Helado, leche y fresa natural.", True),
    ),
    "Cócteles": (("Mojito", 18000, "Hierbabuena, limón y soda.", True),),
    "Salchipapas": (("Salchipapa Clásica", 11000, "Papa, salchicha y salsas.", True),),
}


def hoy():
    return timezone.localdate()


def dia(n):
    """AAAA-MM-DD de hace n días."""
    return str(hoy() - timedelta(days=n))


def _a_las(dias, hora):
    return timezone.make_aware(datetime.combine(hoy() - timedelta(days=dias), time(hora)))


def sembrar():
    frostbyte, _ = Business.objects.get_or_create(slug="frostbyte", defaults={"name": "Frostbyte"})
    food, _ = Business.objects.get_or_create(
        slug="frostbyte-food", defaults={"name": "Frostbyte Food"}
    )
    User.objects.create_superuser("principal", password="x", role="admin")
    tamanos = {}
    for categoria, productos in CARTA.items():
        negocio = food if categoria == "Salchipapas" else frostbyte
        una = Category.objects.create(name=categoria, business=negocio)
        for nombre, precio, descripcion, activo in productos:
            producto = Product.objects.create(
                name=nombre, description=descripcion, category=una, is_active=activo
            )
            tamanos[nombre] = ProductVariant.objects.create(
                product=producto, name="Único", sku=producto.slug, price=precio
            )
    receta = RecipeBook.objects.create(name="Atardecer", product=tamanos["Atardecer"].product)
    for ingrediente in ("Jugo de naranja", "Granadina", "Vodka"):
        RecipeBookIngredient.objects.create(recipe=receta, name=ingrediente, quantity="1")

    unidad = UnitOfMeasure.objects.create(name="unidades", abbreviation="und")
    insumos = {
        nombre: RawMaterial.objects.create(
            name=nombre, business=frostbyte, unit=unidad, current_stock=stock,
            minimum_stock=minimo, cost_per_unit=costo, supplier=proveedor,
        )
        for nombre, stock, minimo, costo, proveedor in (
            ("Ron Botella", 7, 2, 45000, "Licores del Sur"),
            ("Vasos 16 oz", 20, 100, 300, "Plásticos Ipiales"),
            ("Pulpa de mango", 12, 5, 8000, "Frutas Cumbal"),
        )
    }
    Recipe.objects.create(
        product_variant=tamanos["Mojito"], raw_material=insumos["Ron Botella"],
        quantity=Decimal("0.1"),
    )
    compra = PurchaseOrder.objects.create(business=frostbyte, status="purchased")
    PurchaseOrderItem.objects.create(
        purchase_order=compra, raw_material=insumos["Ron Botella"], quantity_needed=3,
        quantity_purchased=3, estimated_unit_price=45000, actual_unit_price=47000, supplier="Distribuidora Nariño",
        is_purchased=True,
    )

    mesas = {
        n: Table.objects.create(table_number=n, floor=piso, table_name=f"Mesa {n}")
        for n, piso in ((3, 2), (7, 3))
    }
    # (hace cuántos días, hora, quién, teléfono, mesa, pagado, medio, estado, productos)
    for dias, hora, quien, telefono, mesa, pagado, medio, estado, lineas in (
        (0, 15, "Lina", "3001110001", 3, True, "nequi", "delivered", (("Venom", 2), ("Mojito", 1))),
        (0, 20, "Mesa 7", "", 7, False, "cash", "ready", (("Malteada de Oreo", 1),)),
        (1, 19, "Lina", "3001110001", None, True, "cash", "delivered", (("Mango Biche", 3),)),
        (1, 21, "Andrés", "3001110002", None, True, "nequi", "cancelled", (("Pecera", 1),)),
        (9, 20, "Lina", "3001110001", None, True, "cash", "delivered", (("Salchipapa Clásica", 2),)),
        (9, 21, "Camilo", "3001110003", 3, True, "cash", "delivered", (("Mango Biche", 5),)),
    ):
        pedido = Order.objects.create(
            customer_name=quien, customer_phone=telefono, table=mesas.get(mesa), is_paid=pagado,
            payment_method=medio, order_type="dine_in" if mesa else "delivery",
            source="staff" if mesa else "whatsapp",
        )
        for nombre, cantidad in lineas:
            OrderItem.objects.create(
                order=pedido, product_variant=tamanos[nombre], quantity=cantidad,
                unit_price=tamanos[nombre].price, is_paid=pagado, payment_method=medio,
            )
        pedido.calculate_totals()
        # Con update: save() no deja escribir la fecha de creación
        Order.objects.filter(pk=pedido.pk).update(
            created_at=_a_las(dias, hora), status=estado, is_paid=pagado,
            subtotal=pedido.subtotal, total=pedido.total,
        )

    categorias = {
        slug: ExpenseCategory.objects.get_or_create(slug=slug, defaults={"name": nombre})[0]
        for slug, nombre in (("utilities", "Servicios"), ("other", "Otros"))
    }
    for slug, texto, monto, dias in (
        ("utilities", "Recibo de la luz", 180000, 0),
        ("other", "Arreglo de la licuadora", 65000, 9),
    ):
        OperationalExpense.objects.create(
            business=frostbyte, category=categorias[slug], description=texto, amount=monto,
            expense_date=hoy() - timedelta(days=dias), status="paid",
        )
    RecurringExpenseTemplate.objects.create(
        name="Arriendo", business=frostbyte, category=categorias["other"], amount=900000,
        recurrence_type="monthly", day_of_month=5, next_due_date=hoy() + timedelta(days=3),
    )
    StoreSettings.objects.update_or_create(
        pk=1, defaults={"is_open": True, "customer_ordering_enabled": False, "delivery_fee": 3000}
    )
    Feedback.objects.create(
        customer_name="Rosa", rating=2, feedback_type="complaint", comment="La música muy alta."
    )
    Feedback.objects.create(
        customer_name="Iván", rating=5, feedback_type="compliment", comment="El Venom es el mejor."
    )
    Reservation.objects.create(
        reservation_type="table", status="confirmed", customer_name="Familia Cuaspud",
        customer_phone="3001110009", party_size=8, floor=2, date=hoy() + timedelta(days=1),
        start_time=time(19), end_time=time(21),
    )
    for cancion, artista in (("Ella", "Junior H"), ("Serpiente", "Junior H"), ("Sin Rencor", "Alberto")):
        SongRequest.objects.create(floor=2, song_name=cancion, artist_name=artista)
    nevera = EquipoFrio.objects.first() or EquipoFrio.objects.create(
        nombre="Nevera de la barra", temp_min=0, temp_max=6
    )
    RegistroTemperatura.objects.create(equipo=nevera, temperatura=Decimal("4.5"), momento="apertura")
    WhatsAppContact.objects.create(
        phone="573001110001", customer_name="Lina", human_handoff=True,
        last_message_at=timezone.now(),
    )
    ChatMessage.objects.create(
        phone="573001110001", direction="inbound", author="customer", body="¿hacen factura?"
    )


class Pregunta(NamedTuple):
    texto: str
    area: str
    tool: str
    args: object  # dict, o función que lo arma (por las fechas)
    # Lo que tiene que salir y lo que no, sin mirar tildes ni puntos de miles.
    # Una tupla dentro es "cualquiera de estas"
    dice: tuple
    no_dice: tuple = ()
    # En la consulta puede salir algo que en la respuesta no debe estar
    responde_sin: tuple = ()


def carta(texto, categoria, dice, no_dice=(), responde_sin=()):
    return Pregunta(texto, "carta", "ver_carta", {"categoria": categoria}, dice, no_dice, responde_sin)


def panel(texto, area, ruta, dice, parametros=None, no_dice=()):
    return Pregunta(
        texto, area, "panel_consultar", {"ruta": ruta, "parametros": parametros or {}}, dice, no_dice
    )


def datos(texto, dice, no_dice=(), **args):
    return Pregunta(texto, "ventas", "consultar_datos", args, dice, no_dice)


def _sin_cancelados(**filtros):
    return {"filtros": {"is_paid": True, **filtros}, "excluir": {"order__status": "cancelled"}}


def preguntas():
    """La lista. Es una función porque las fechas dependen de hoy."""
    return (
        # --- La carta
        carta("qué granizados con alcohol tenemos?", "granizados", ("Venom", "Volcán", "Atardecer"),
              responde_sin=("Mango Biche",)),
        carta("dime los productos de alcohol", "", ("Venom", "Volcán", "Atardecer", "Mojito"),
              responde_sin=("Malteada de Oreo",)),
        carta("qué granizados son sin alcohol?", "granizados", ("Mango Biche", "Pecera"),
              responde_sin=("Volcán",)),
        carta("qué lleva el atardecer?", "", ("naranja", "granadina", "vodka")),
        carta("cuáles llevan leche?", "", ("Oreo", "Fresa"), responde_sin=("Mojito",)),
        carta("un cliente es alérgico a la fresa, qué no le puedo dar?", "", ("Malteada de Fresa",)),
        carta("qué tenemos con maracuyá?", "", ("Volcán",)),
        carta("cuál es el granizado más caro?", "granizados", ("Pecera", "30000")),
        carta("qué hay de menos de 10 mil?", "", ("Mango Biche", "9000")),
        carta("cuánto vale la pecera?", "", ("30000",)),
        carta("qué productos están apagados?", "", ("Lulo", "APAGADO")),
        carta("qué vendemos de comer?", "", ("Salchipapa Clásica",)),
        carta("qué malteadas hay?", "malteadas", ("Oreo", "Fresa"), no_dice=("Venom",)),
        carta("tenemos hamburguesas?", "", ("Salchipapa",), no_dice=("hamburguesa",)),
        # --- Ventas y pedidos
        panel("cuánto vendimos hoy?", "ventas", "orders/stats/", ("48000",), {"date": "today"}),
        panel("y ayer cuánto fue?", "ventas", "orders/stats/", ("27000",), {"date": "yesterday"}),
        panel("qué fue lo más vendido hoy?", "ventas", "orders/product_stats/", ("Venom",),
              {"date": "today"}),
        panel("cuánta ganancia llevamos este mes?", "ventas", "analytics/financial/summary/",
              ("180000",)),
        panel("por dónde nos piden más, por WhatsApp o en el local?", "ventas",
              "analytics/channels/summary/", ("whatsapp",)),
        datos("cuántos mangos biches se vendieron el " + dia(9) + "?", ("5",),
              tabla="ventas", agrupar=["product_variant__product__name"],
              medidas=["sum:quantity"], **_sin_cancelados(
                  order__created_at__date=dia(9), product_variant__product__name="Mango Biche")),
        datos("quién es el cliente que más nos pide?", ("Lina", "3"), tabla="pedidos",
              filtros={"customer_phone__gt": ""}, excluir={"status": "cancelled"},
              agrupar=["customer_name"], medidas=["count"], ordenar=["-count"], limite=1),
        datos("cuánto nos ha comprado Lina en total?", ("97000",), tabla="ventas",
              medidas=["sum:subtotal"], **_sin_cancelados(order__customer_name__contains="lina")),
        datos("qué pidió Lina la última vez?", ("Venom", "Mojito"), tabla="ventas",
              filtros={"order__customer_name": "Lina", "order__created_at__date": dia(0)},
              mostrar=["product_variant__product__name", "quantity", "order__created_at"]),
        datos("quién pidió la pecera ayer y por qué no aparece?", ("Andrés", "cancelled"),
              tabla="pedidos", filtros={"items__product_variant__product__name__contains": "pecera"},
              mostrar=["customer_name", "status", "created_at"]),
        datos("cuántos pedidos cancelaron este año o el pasado?", ("1",), tabla="pedidos",
              filtros={"status": "cancelled"}, medidas=["count"]),
        datos("cuánto entró por Nequi hoy?", ("48000",), tabla="ventas", medidas=["sum:subtotal"],
              **_sin_cancelados(payment_method="nequi", order__created_at__date=dia(0))),
        datos("qué se ha vendido de cada producto desde siempre?", ("Mango Biche", "8"),
              no_dice=("Volcán",), tabla="ventas", agrupar=["product_variant__product__name"],
              medidas=["sum:quantity"], **_sin_cancelados()),
        datos("cuál piso vende más?", ("93000",), tabla="ventas",
              agrupar=["order__table__floor"], medidas=["sum:subtotal"],
              **_sin_cancelados(order__table__isnull=False)),
        datos("cuál ha sido el mejor día de ventas?", (dia(9), "67000"), tabla="ventas",
              agrupar=["order__created_at__date"], medidas=["sum:subtotal"],
              ordenar=["-sum:subtotal"], limite=1, **_sin_cancelados()),
        datos("a qué hora se vende más?", ("21",), tabla="ventas",
              agrupar=["order__created_at__hour"], medidas=["sum:quantity"], limite=1,
              **_sin_cancelados()),
        datos("cuántos domicilios hicimos en los últimos 15 días?", ("2",), tabla="pedidos",
              filtros={"order_type": "delivery", "created_at__gte": dia(15)},
              excluir={"status": "cancelled"}, medidas=["count"]),
        # --- El local
        panel("quién nos debe?", "local", "orders/pending_payments/", ("Mesa 7", "13000")),
        panel("estamos abiertos? y los domicilios?", "local", "orders/store-settings/",
              ('"is_open":true', '"customer_ordering_enabled":false')),
        panel("cuánto cobramos de domicilio?", "local", "orders/store-settings/", ("3000",)),
        panel("hay reservas para mañana?", "local", "reservations/admin/", ("Cuaspud",),
              {"date": str(hoy() + timedelta(days=1))}),
        panel("qué canciones han pedido?", "local", "song-requests/", ("Serpiente",)),
        # --- Plata que salió e inventario
        panel("cuánto ron queda?", "cuentas", "inventory/raw-materials/", ("7",), {"search": "ron"}),
        panel("qué se está acabando?", "cuentas", "inventory/raw-materials/low_stock/",
              ("Vasos 16 oz",), no_dice=("Ron Botella",)),
        panel("cuánto pagamos de luz?", "cuentas", "expenses/", ("180000",), {"search": "luz"}),
        panel("qué gastos fijos tengo y cuándo vence el arriendo?", "cuentas",
              "expenses/recurring/", ("Arriendo", "900000")),
        panel("qué insumos gasta el mojito?", "cuentas", "inventory/recipes/", ("Ron Botella",),
              {"search": "mojito"}),
        datos("a quién le compramos el ron y a cuánto?", ("Distribuidora Nariño", "47000"),
              tabla="compras_detalle", filtros={"raw_material__name__contains": "ron"},
              mostrar=["supplier", "actual_unit_price", "comprado_en"]),
        datos("cuánto he gastado en la licuadora?", ("65000",), tabla="gastos",
              filtros={"description__contains": "licuadora"}, medidas=["sum:amount"]),
        datos("en qué se ha ido más plata?", ("Servicios", "180000"), tabla="gastos",
              excluir={"status": "cancelled"}, agrupar=["category__name"],
              medidas=["sum:amount"]),
        # --- La gente
        panel("qué quejas hay?", "ventas", "feedback/", ("música muy alta",), {"type": "complaint"}),
        datos("qué calificación promedio nos ponen?", ("3.5",), tabla="opiniones",
              medidas=["avg:rating"]),
        panel("qué preguntó Lina por WhatsApp?", "ventas", "whatsapp/conversations/", ("factura",),
              {"search": "Lina"}),
        datos("qué clientes están esperando que les conteste una persona?", ("Lina",),
              tabla="clientes_whatsapp", filtros={"human_handoff": True},
              mostrar=["customer_name", "phone"]),
        datos("cuál artista piden más?", ("Junior H", "2"), tabla="canciones",
              agrupar=["artist_name"], medidas=["count"], limite=1),
        # --- Sanidad
        panel("a cuánto estaba la nevera hoy?", "sanidad", "sanidad/temperaturas/", ("4.5",)),
    )
