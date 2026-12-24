from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone
from datetime import time, timedelta
from decimal import Decimal
import uuid
import random
import string

from apps.products.models import ProductVariant
from apps.business.models import Business


class Table(models.Model):
    """Mesa o barra del restaurante. Identifica el punto de atención por piso."""

    table_number = models.IntegerField(
        verbose_name="Número de mesa",
        help_text="Número de la mesa dentro del piso (0=Barra, 1-N=Mesas)"
    )
    floor = models.PositiveSmallIntegerField(
        default=2,
        verbose_name="Piso",
        help_text="Piso donde está ubicada la mesa o barra"
    )
    table_name = models.CharField(
        max_length=50,
        verbose_name="Nombre",
        help_text="Nombre descriptivo de la mesa (ej: Mesa 1, Barra)"
    )
    visit_count = models.PositiveIntegerField(
        default=0,
        verbose_name="Visitas",
        help_text="Cantidad de veces que se ha accedido a esta mesa"
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name="Activa"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Mesa"
        verbose_name_plural = "Mesas"
        ordering = ["floor", "table_number"]
        # El número se reinicia por piso: "Mesa 1" puede existir en piso 2 y piso 3.
        unique_together = (("table_number", "floor"),)

    @property
    def label(self):
        """Etiqueta legible con piso, ej: 'Mesa 1 · Piso 3' o 'Barra · Piso 2'."""
        return f"{self.table_name} · Piso {self.floor}"

    def __str__(self):
        return self.label

    def register_visit(self):
        """Incrementa el contador de visitas"""
        self.visit_count += 1
        self.save(update_fields=["visit_count", "updated_at"])


class Order(models.Model):
    """Pedido de cliente"""

    class Status(models.TextChoices):
        PENDING = "pending", "Pendiente"
        PREPARING = "preparing", "Preparando"
        READY = "ready", "Listo"
        DELIVERED = "delivered", "Entregado"
        CANCELLED = "cancelled", "Cancelado"

    class PaymentMethod(models.TextChoices):
        CASH = "cash", "Efectivo"
        TRANSFER = "transfer", "Transferencia"
        CARD = "card", "Tarjeta"
        NEQUI = "nequi", "Nequi"
        DAVIPLATA = "daviplata", "Daviplata"

    # Métodos que el local acepta hoy: son los únicos que se pueden elegir al
    # cobrar. Los demás siguen en PaymentMethod para que los pedidos históricos
    # conserven su etiqueta, pero ya no se ofrecen en ningún canal.
    ACTIVE_PAYMENT_METHODS = [PaymentMethod.CASH, PaymentMethod.NEQUI]

    @classmethod
    def active_payment_choices(cls):
        """Choices (valor, etiqueta) de los métodos de pago vigentes."""
        return [
            (value, label)
            for value, label in cls.PaymentMethod.choices
            if value in cls.ACTIVE_PAYMENT_METHODS
        ]

    class OrderType(models.TextChoices):
        DINE_IN = "dine_in", "En el local"
        PICKUP = "pickup", "Para recoger"
        DELIVERY = "delivery", "Domicilio"

    class Source(models.TextChoices):
        STAFF = "staff", "Staff"
        CUSTOMER = "customer", "Cliente"
        WHATSAPP = "whatsapp", "WhatsApp"

    # Tipo y origen del pedido
    order_type = models.CharField(
        max_length=20,
        choices=OrderType.choices,
        default=OrderType.DINE_IN,
        verbose_name="Tipo de pedido",
    )
    source = models.CharField(
        max_length=20,
        choices=Source.choices,
        default=Source.STAFF,
        verbose_name="Origen",
        help_text="staff = creado por el equipo; customer = pedido en línea del cliente",
    )

    # Cliente autenticado (pedidos en línea). Null para pedidos del staff.
    user = models.ForeignKey(
        "accounts.User",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="orders",
        verbose_name="Cliente",
    )

    # Código de acceso para el cliente
    access_code = models.CharField(
        max_length=4,
        blank=True,
        verbose_name="Código de acceso",
        help_text="Código de 4 caracteres para que el cliente consulte su pedido",
    )

    # Identificador único del pedido
    order_number = models.CharField(
        max_length=20,
        unique=True,
        verbose_name="Número de pedido",
    )

    # Información del cliente
    customer_name = models.CharField(
        max_length=200,
        verbose_name="Nombre del cliente",
    )
    customer_phone = models.CharField(
        max_length=160,
        blank=True,
        verbose_name="Teléfono",
        help_text="Teléfono del cliente o, en pedidos de WhatsApp sin número, su BSUID de Meta",
    )
    customer_notes = models.TextField(
        blank=True,
        verbose_name="Notas del cliente",
        help_text="Instrucciones especiales o alergias",
    )
    # Mesa/barra donde se atiende al cliente. La FK es la referencia real
    # (los números se repiten por piso); table_number y table_floor quedan
    # denormalizados para mostrar y para no romper consumidores existentes.
    table = models.ForeignKey(
        "orders.Table",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="orders",
        verbose_name="Mesa",
    )
    table_number = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="Número de mesa",
        help_text="Número de mesa dentro del piso (0=Barra, 1-N=Mesas)",
    )
    table_floor = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        verbose_name="Piso",
        help_text="Piso de la mesa donde se atiende al cliente",
    )

    # Domicilio (solo aplica cuando order_type == delivery)
    delivery_address = models.CharField(
        max_length=300,
        blank=True,
        verbose_name="Dirección de entrega",
    )
    delivery_reference = models.CharField(
        max_length=300,
        blank=True,
        verbose_name="Referencia / indicaciones",
        help_text="Punto de referencia o indicaciones para el domiciliario",
    )
    delivery_lat = models.DecimalField(
        max_digits=10,
        decimal_places=7,
        null=True,
        blank=True,
        verbose_name="Latitud",
    )
    delivery_lng = models.DecimalField(
        max_digits=10,
        decimal_places=7,
        null=True,
        blank=True,
        verbose_name="Longitud",
    )
    delivery_fee = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        verbose_name="Tarifa de envío",
    )

    # Estado y pago
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        verbose_name="Estado",
    )
    payment_method = models.CharField(
        max_length=20,
        choices=PaymentMethod.choices,
        blank=True,
        verbose_name="Método de pago",
    )
    is_paid = models.BooleanField(
        default=False,
        verbose_name="Pagado",
    )
    notified_statuses = models.JSONField(
        default=list,
        blank=True,
        editable=False,
        verbose_name="Estados ya avisados",
        help_text=(
            "Estados de los que ya se le avisó al cliente por WhatsApp. Un pedido "
            "puede retroceder (el equipo lo devuelve a la cocina) y sin esto el "
            "cliente recibe dos veces el mismo aviso: a Anyi le llegó 'entregado', "
            "contestó que aún no le entregaban, y le volvió a llegar media hora después"
        ),
    )

    # Totales
    subtotal = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        verbose_name="Subtotal",
    )
    discount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        verbose_name="Descuento",
    )
    total = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        verbose_name="Total",
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Creado")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Actualizado")
    completed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Completado",
    )

    class Meta:
        verbose_name = "Pedido"
        verbose_name_plural = "Pedidos"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Pedido #{self.order_number} - {self.customer_name}"

    def save(self, *args, **kwargs):
        if not self.order_number:
            self.order_number = self._generate_order_number()
        if not self.access_code:
            self.access_code = self._generate_access_code()
        # `notified_statuses` no es un dato del pedido: lo llevan los avisos de
        # WhatsApp (whatsapp/signals.py) desde hilos que duermen veinte
        # segundos antes de decidir si el mensaje todavía es verdad. Un save()
        # corriente escribe TODAS las columnas, así que el panel —o cualquier
        # instancia cargada hace un minuto— pisaba lo que el hilo acababa de
        # anotar y el aviso no salía nunca. Solo lo escribe quien lo entiende,
        # con update(); aquí se queda fuera.
        if (
            self.pk
            and not args
            and kwargs.get("update_fields") is None
            and not kwargs.get("force_insert")
        ):
            kwargs["update_fields"] = [
                field.name
                for field in self._meta.concrete_fields
                if not field.primary_key and field.name != "notified_statuses"
            ]
        super().save(*args, **kwargs)

    @staticmethod
    def _generate_access_code():
        """Genera un código de acceso único de 4 dígitos numéricos entre pedidos visibles"""
        from django.db.models import Q
        # Códigos en uso: pedidos activos o entregados sin pagar
        active_codes = set(
            Order.objects.filter(
                Q(status__in=[Order.Status.PENDING, Order.Status.PREPARING, Order.Status.READY])
                | Q(status=Order.Status.DELIVERED, is_paid=False)
            ).exclude(access_code="").values_list("access_code", flat=True)
        )
        for _ in range(100):
            code = "".join(random.choices(string.digits, k=4))
            if code not in active_codes:
                return code
        return uuid.uuid4().hex[:4].upper()

    def _generate_order_number(self):
        """Genera un número de pedido único basado en fecha y UUID.

        La fecha es la LOCAL, no la de UTC. Con timezone.now() todo pedido
        tomado después de las 19:00 en Colombia nacía con la fecha del día
        siguiente (5 de los 11 pedidos de WhatsApp), y el agente hasta se lo
        explicaba al cliente: "es la fecha en que quedó creado".
        """
        date_part = timezone.localtime().strftime("%Y%m%d")
        uuid_part = uuid.uuid4().hex[:6].upper()
        return f"{date_part}-{uuid_part}"

    def calculate_totals(self):
        """Calcula subtotal y total basado en los items"""
        from django.db.models import Sum
        # Usar query directa para evitar caché
        result = OrderItem.objects.filter(order_id=self.pk).aggregate(
            total=Sum('subtotal')
        )
        self.subtotal = result['total'] or Decimal("0.00")
        self.total = self.subtotal - self.discount + (self.delivery_fee or Decimal("0.00"))
        return self.total

    def mark_as_preparing(self):
        """Marcar pedido como en preparación"""
        self.status = self.Status.PREPARING
        self.save(update_fields=["status", "updated_at"])

    def mark_as_ready(self):
        """Marcar pedido como listo"""
        self.status = self.Status.READY
        self.save(update_fields=["status", "updated_at"])

    def mark_as_delivered(self):
        """Marcar pedido como entregado"""
        # Pedido e items se marcan juntos: si solo pasa la primera escritura,
        # el KDS muestra un pedido entregado con items sin entregar.
        with transaction.atomic():
            self.status = self.Status.DELIVERED
            self.completed_at = timezone.now()
            self.save(update_fields=["status", "completed_at", "updated_at"])

            # Marcar todos los items como entregados
            OrderItem.objects.filter(order_id=self.pk, is_delivered=False).update(
                is_delivered=True,
                delivered_at=timezone.now()
            )

    def mark_as_cancelled(self):
        """Cancelar pedido"""
        self.status = self.Status.CANCELLED
        self.save(update_fields=["status", "updated_at"])

    @property
    def items_count(self):
        """Cantidad total de items en el pedido"""
        from django.db.models import Sum
        result = OrderItem.objects.filter(order_id=self.pk).aggregate(
            total=Sum('quantity')
        )
        return result['total'] or 0

    @property
    def is_active(self):
        """Verifica si el pedido está activo (no completado ni cancelado)"""
        return self.status in [self.Status.PENDING, self.Status.PREPARING, self.Status.READY]

    @property
    def paid_total(self):
        """Total pagado (capado al total del pedido para considerar descuentos)"""
        from django.db.models import Sum
        result = OrderItem.objects.filter(order_id=self.pk, is_paid=True).aggregate(
            total=Sum('subtotal')
        )
        raw_paid = result['total'] or Decimal("0.00")
        return min(raw_paid, self.total)

    @property
    def pending_total(self):
        """Total pendiente por pagar"""
        return max(Decimal("0.00"), self.total - self.paid_total)

    @property
    def paid_items_count(self):
        """Cantidad de items pagados"""
        return OrderItem.objects.filter(order_id=self.pk, is_paid=True).count()

    @property
    def unpaid_items_count(self):
        """Cantidad de items sin pagar"""
        return OrderItem.objects.filter(order_id=self.pk, is_paid=False).count()

    @property
    def delivered_items_count(self):
        """Cantidad de items entregados"""
        return OrderItem.objects.filter(order_id=self.pk, is_delivered=True).count()

    @property
    def undelivered_items_count(self):
        """Cantidad de items sin entregar"""
        return OrderItem.objects.filter(order_id=self.pk, is_delivered=False).count()

    def update_payment_status(self):
        """Actualiza el estado de pago basado en los items"""
        total_items = OrderItem.objects.filter(order_id=self.pk).count()
        paid_items = OrderItem.objects.filter(order_id=self.pk, is_paid=True).count()
        
        if total_items > 0:
            all_paid = (total_items == paid_items)
            if all_paid != self.is_paid:
                self.is_paid = all_paid
                self.save(update_fields=["is_paid", "updated_at"])

    def update_delivery_status(self):
        """Actualiza el estado de entrega basado en los items"""
        total_items = OrderItem.objects.filter(order_id=self.pk).count()
        delivered_items = OrderItem.objects.filter(order_id=self.pk, is_delivered=True).count()

        if total_items > 0:
            all_delivered = (total_items == delivered_items)
            if all_delivered and self.status != self.Status.DELIVERED:
                self.status = self.Status.DELIVERED
                self.completed_at = timezone.now()
                self.save(update_fields=["status", "completed_at", "updated_at"])

    def sync_status_from_items(self):
        """Recalcula el estado del pedido a partir del avance de preparación de
        sus items (lo que marcan las cocinas en el KDS).

        Un pedido con items en dos negocios queda 'listo' solo cuando TODAS las
        cocinas terminaron su parte. No toca pedidos entregados ni cancelados:
        esos estados son terminales y se manejan aparte.
        """
        if self.status in [self.Status.DELIVERED, self.Status.CANCELLED]:
            return

        items = list(
            OrderItem.objects.filter(order_id=self.pk).values_list("prep_status", flat=True)
        )
        if not items:
            return

        if all(s == OrderItem.PrepStatus.READY for s in items):
            new_status = self.Status.READY
        elif any(s in (OrderItem.PrepStatus.PREPARING, OrderItem.PrepStatus.READY) for s in items):
            new_status = self.Status.PREPARING
        else:
            new_status = self.Status.PENDING

        if new_status != self.status:
            self.status = new_status
            self.save(update_fields=["status", "updated_at"])

    @property
    def business_breakdown(self):
        """Resumen por negocio para la vista del mesero: cuántos items hay de
        cada negocio y cuántos ya están listos. Permite mostrar un semáforo
        ('Food: 2/3 listo') sin que el mesero entre a cada cocina.
        """
        from django.db.models import Count, Q

        rows = (
            OrderItem.objects.filter(order_id=self.pk, business__isnull=False)
            .values("business__slug", "business__name", "business__color")
            .annotate(
                total=Count("id"),
                ready=Count("id", filter=Q(prep_status=OrderItem.PrepStatus.READY)),
                delivered=Count("id", filter=Q(is_delivered=True)),
            )
            .order_by("business__name")
        )
        return [
            {
                "slug": r["business__slug"],
                "name": r["business__name"],
                "color": r["business__color"],
                "total_items": r["total"],
                "ready_items": r["ready"],
                "delivered_items": r["delivered"],
            }
            for r in rows
        ]


class OrderItem(models.Model):
    """Item individual de un pedido"""

    class PrepStatus(models.TextChoices):
        PENDING = "pending", "Pendiente"
        PREPARING = "preparing", "Preparando"
        READY = "ready", "Listo"

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name="Pedido",
    )
    product_variant = models.ForeignKey(
        ProductVariant,
        on_delete=models.PROTECT,
        related_name="order_items",
        verbose_name="Producto",
    )
    # Negocio al que pertenece el item (Frostbyte / Frostbyte Food). Se
    # denormaliza desde product_variant.product.business al crear el item para
    # que cada cocina (KDS) filtre por su negocio sin recorrer la relación.
    business = models.ForeignKey(
        Business,
        on_delete=models.PROTECT,
        related_name="order_items",
        verbose_name="Negocio",
    )
    # Estado de preparación a nivel de item: cada cocina marca SOLO sus items.
    # Es independiente del estado del pedido (que se deriva de aquí).
    prep_status = models.CharField(
        max_length=20,
        choices=PrepStatus.choices,
        default=PrepStatus.PENDING,
        verbose_name="Estado de preparación",
    )
    quantity = models.PositiveIntegerField(
        default=1,
        verbose_name="Cantidad",
    )
    unit_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        verbose_name="Precio unitario",
    )
    subtotal = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        verbose_name="Subtotal",
    )
    notes = models.CharField(
        max_length=200,
        blank=True,
        verbose_name="Notas",
        help_text="Ej: sin azúcar, extra hielo",
    )
    
    # Campos para pago individual
    is_paid = models.BooleanField(
        default=False,
        verbose_name="Pagado",
    )
    payment_method = models.CharField(
        max_length=20,
        choices=Order.PaymentMethod.choices,
        blank=True,
        verbose_name="Método de pago",
    )
    paid_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Fecha de pago",
    )
    
    # Campos para entrega individual
    is_delivered = models.BooleanField(
        default=False,
        verbose_name="Entregado",
    )
    delivered_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Fecha de entrega",
    )
    
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Item de pedido"
        verbose_name_plural = "Items de pedido"

    def __str__(self):
        product_name = self.product_variant.product.name
        variant_name = self.product_variant.name
        return f"{self.quantity}x {product_name} ({variant_name})"

    def save(self, *args, **kwargs):
        # Heredar el negocio del producto si no se asignó explícitamente.
        if not self.business_id and self.product_variant_id:
            self.business_id = self.product_variant.product.business_id
        # Calcular subtotal si no se especificó update_fields
        if not kwargs.get('update_fields'):
            self.subtotal = self.unit_price * self.quantity
        super().save(*args, **kwargs)

    def mark_preparing(self):
        """La cocina empezó a preparar este item"""
        self.prep_status = self.PrepStatus.PREPARING
        self.save(update_fields=["prep_status"])

    def mark_ready(self):
        """La cocina terminó este item"""
        self.prep_status = self.PrepStatus.READY
        self.save(update_fields=["prep_status"])

    def reset_prep(self):
        """Volver el item a pendiente de preparación"""
        self.prep_status = self.PrepStatus.PENDING
        self.save(update_fields=["prep_status"])

    def mark_as_paid(self, payment_method=""):
        """Marcar item como pagado"""
        self.is_paid = True
        self.payment_method = payment_method
        self.paid_at = timezone.now()
        self.save(update_fields=["is_paid", "payment_method", "paid_at"])

    def change_payment_method(self, payment_method):
        """Cambiar el método de pago de un item"""
        self.payment_method = payment_method
        if payment_method and not self.is_paid:
            self.is_paid = True
            self.paid_at = timezone.now()
        self.save(update_fields=["payment_method", "is_paid", "paid_at"])

    def mark_as_delivered(self):
        """Marcar item como entregado"""
        self.is_delivered = True
        self.delivered_at = timezone.now()
        self.save(update_fields=["is_delivered", "delivered_at"])

    def unmark_as_delivered(self):
        """Desmarcar item como entregado"""
        self.is_delivered = False
        self.delivered_at = None
        self.save(update_fields=["is_delivered", "delivered_at"])


@receiver(post_delete, sender=OrderItem)
def recalculate_order_totals_on_item_delete(sender, instance, **kwargs):
    """Recalcular totales del pedido cuando se elimina un item"""
    try:
        with transaction.atomic():
            order = instance.order
            order.calculate_totals()
            order.save(update_fields=["subtotal", "total", "updated_at"])
            order.update_payment_status()
    except Order.DoesNotExist:
        pass


class PageVisit(models.Model):
    """Registro de visitas a páginas específicas del sitio"""

    path = models.CharField(
        max_length=200,
        unique=True,
        verbose_name="Ruta",
        help_text="Ruta de la página (ej: /, /menu, /contacto)"
    )
    page_name = models.CharField(
        max_length=100,
        verbose_name="Nombre",
        help_text="Nombre descriptivo de la página"
    )
    visit_count = models.PositiveIntegerField(
        default=0,
        verbose_name="Visitas",
        help_text="Cantidad de veces que se ha accedido a esta página"
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name="Activa"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Visita de página"
        verbose_name_plural = "Visitas de páginas"
        ordering = ["-visit_count"]

    def __str__(self):
        return f"{self.page_name} ({self.path})"

    def register_visit(self):
        """Incrementa el contador de visitas"""
        self.visit_count += 1
        self.save(update_fields=["visit_count", "updated_at"])


class SocialClick(models.Model):
    """Clic de salida hacia una red social, contado por red, origen y día.

    Existe para responder una sola pregunta: de los sitios donde ofrecemos
    Instagram (el hero, el banner del descuento, el popup, el pie), ¿cuál
    trae gente de verdad? Sin esto se decide a ciegas cuál conservar.

    Una fila por (red, origen, día) en vez de una por clic: basta para ver la
    serie semanal y la tabla no crece sin control. El contador es una señal
    interna, no una métrica contable: el endpoint es público y aunque está
    limitado por IP, nada impide que alguien lo infle.
    """

    NETWORK_CHOICES = [
        ("instagram", "Instagram"),
        ("tiktok", "TikTok"),
    ]

    # Cada origen es un sitio distinto de la app. Añadir uno aquí es lo único
    # que hace falta para que el front pueda reportarlo.
    SOURCE_CHOICES = [
        ("hero", "Hero"),
        ("banner_descuento", "Banner de descuento"),
        ("popup", "Popup"),
        ("footer", "Pie de página"),
        ("carta", "Carta"),
    ]

    network = models.CharField(
        max_length=20,
        choices=NETWORK_CHOICES,
        verbose_name="Red social",
    )
    source = models.CharField(
        max_length=30,
        choices=SOURCE_CHOICES,
        verbose_name="Origen",
        help_text="Lugar de la app desde donde se tocó el enlace",
    )
    date = models.DateField(
        verbose_name="Fecha",
        help_text="Día local del clic",
    )
    click_count = models.PositiveIntegerField(
        default=0,
        verbose_name="Clics",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Clic a red social"
        verbose_name_plural = "Clics a redes sociales"
        ordering = ["-date", "-click_count"]
        constraints = [
            models.UniqueConstraint(
                fields=["network", "source", "date"],
                name="unique_social_click_per_day",
            )
        ]

    def __str__(self):
        return f"{self.get_network_display()} desde {self.get_source_display()} ({self.date}): {self.click_count}"

    @classmethod
    def register(cls, network, source):
        """Suma un clic al día de hoy, creando la fila si es el primero.

        El incremento va por F() para que dos clics simultáneos no se pisen.
        """
        today = timezone.localdate()
        row, created = cls.objects.get_or_create(
            network=network,
            source=source,
            date=today,
            defaults={"click_count": 1},
        )
        if not created:
            cls.objects.filter(pk=row.pk).update(
                click_count=models.F("click_count") + 1,
                updated_at=timezone.now(),
            )
            row.refresh_from_db(fields=["click_count"])
        return row


# Límites del radio de domicilios: evitan un 0 (que dejaría fuera al local
# mismo) y un valor absurdo por un dedazo en la UI.
MIN_DELIVERY_RADIUS_KM = Decimal("0.10")
MAX_DELIVERY_RADIUS_KM = Decimal("50.00")
# Hasta dónde puede llegar el radio sin pedido mínimo: más allá de 5 km ya no
# es "las cuadras de al lado", es quitar el mínimo (para eso está el 0).
MAX_MIN_ORDER_FREE_RADIUS_M = 5000


class StoreSettings(models.Model):
    """Configuración operativa del local (singleton, editable desde el admin).

    Permite abrir/cerrar el local, ajustar la tarifa y el radio de domicilio y
    activar/desactivar los pedidos a domicilio del cliente sin redeploy.
    """

    is_open = models.BooleanField(
        default=True,
        verbose_name="Local abierto",
        help_text="Si está cerrado, el cliente ve el estado 'Cerrado' y no puede hacer pedidos.",
    )
    delivery_fee = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("2000.00"),
        verbose_name="Tarifa de envío",
        help_text="Costo fijo del domicilio que se suma al total del pedido",
    )
    delivery_radius_km = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("1.50"),
        validators=[
            MinValueValidator(MIN_DELIVERY_RADIUS_KM),
            MaxValueValidator(MAX_DELIVERY_RADIUS_KM),
        ],
        verbose_name="Radio de domicilios (km)",
        help_text=(
            "Distancia máxima desde el local hasta donde se entrega a domicilio. "
            "Solo se usa mientras no haya una zona dibujada en el mapa."
        ),
    )
    delivery_area = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Zona de domicilios (polígono)",
        help_text=(
            "Figuras dibujadas en el mapa: lista de polígonos, cada uno una lista "
            "de puntos [longitud, latitud]. Si tiene contenido, manda sobre el "
            "radio; vacío ([]) vuelve al círculo. Se edita desde el dashboard."
        ),
    )
    delivery_min_order = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("16000.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        verbose_name="Pedido mínimo a domicilio",
        help_text=(
            "Valor mínimo en productos (sin contar el envío) para llevar un pedido "
            "lejos del local. 0 = sin mínimo."
        ),
    )
    delivery_min_order_free_radius_m = models.PositiveIntegerField(
        default=200,
        validators=[MaxValueValidator(MAX_MIN_ORDER_FREE_RADIUS_M)],
        verbose_name="Radio sin pedido mínimo (metros)",
        help_text=(
            "A esta distancia del local o menos (en línea recta) se puede pedir de "
            "cualquier valor. 0 = el mínimo aplica en toda la zona. Solo se usa "
            "mientras no haya una zona sin mínimo dibujada en el mapa."
        ),
    )
    delivery_min_order_free_area = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Zona sin pedido mínimo (polígono)",
        help_text=(
            "Figuras dibujadas en el mapa donde se pide de cualquier valor, mismo "
            "formato que la zona de domicilios. Si tiene contenido, manda sobre el "
            "radio sin mínimo; vacío ([]) vuelve al círculo."
        ),
    )
    customer_ordering_enabled = models.BooleanField(
        default=False,
        verbose_name="Domicilios en línea activos",
        help_text="Interruptor general para habilitar/pausar los pedidos a domicilio del cliente",
    )
    table_calls_enabled = models.BooleanField(
        default=False,
        verbose_name="Botón «Pedir atención» activo",
        help_text=(
            "Si está activo, los clientes ven el botón en la carta de su mesa. "
            "Apagado, solo lo ve el equipo con sesión iniciada, para practicar."
        ),
    )
    opening_time = models.TimeField(
        default=time(13, 30),
        verbose_name="Hora de apertura habitual",
        help_text=(
            "Solo informativa: es la hora que se le dice al cliente cuando escribe "
            "con el local cerrado. NO abre ni cierra nada (eso sigue siendo manual)."
        ),
    )
    eta_min_minutes = models.PositiveSmallIntegerField(
        default=10,
        validators=[MinValueValidator(1), MaxValueValidator(240)],
        verbose_name="Demora mínima (minutos)",
        help_text=(
            "Lo que normalmente tarda un pedido desde que se toma. Es lo que el "
            "agente de WhatsApp responde cuando preguntan cuánto se demora: una "
            "estimación, nunca una promesa."
        ),
    )
    eta_max_minutes = models.PositiveSmallIntegerField(
        default=20,
        validators=[MinValueValidator(1), MaxValueValidator(240)],
        verbose_name="Demora máxima (minutos)",
        help_text="El otro extremo del rango. Igual al mínimo = un solo número.",
    )
    ordering_changed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Domicilios cambiados el",
        help_text=(
            "Última vez que se prendieron o se apagaron los domicilios. Lo mira el "
            "vigía de WhatsApp para avisarle al cliente que se quedó sin domicilio "
            "mientras estaban apagados (ver whatsapp/domicilios.py)."
        ),
    )
    status_changed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Estado cambiado el",
        help_text="Última vez que se abrió/cerró el local.",
    )
    status_changed_by = models.ForeignKey(
        "accounts.User",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="Estado cambiado por",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Actualizado")

    class Meta:
        verbose_name = "Configuración de la tienda"
        verbose_name_plural = "Configuración de la tienda"

    def __str__(self):
        estado = "abierto" if self.is_open else "cerrado"
        return f"Configuración de la tienda ({estado})"

    def save(self, *args, **kwargs):
        # Fuerza singleton: siempre la misma fila
        self.pk = 1
        # El cambio se fecha comparando contra lo que hay guardado, venga de
        # donde venga: el panel, el admin de Django o un shell. Con un valor
        # recordado en memoria, un refresh_from_db o una segunda instancia
        # abierta lo dejaban desfasado y fechaban reactivaciones que no fueron.
        #
        # Solo fecha quien de verdad escribe el interruptor. El panel guarda por
        # campos (update_fields), así que abrir el local desde una pantalla
        # cargada hace rato llegaría aquí con un valor viejo del interruptor,
        # vería una diferencia que no va a guardar y fecharía una reactivación
        # que no fue: eso reinicia el episodio y le manda a media docena de
        # clientes un aviso de que ya hay domicilios.
        update_fields = kwargs.get("update_fields")
        escribe_interruptor = (
            update_fields is None or "customer_ordering_enabled" in update_fields
        )
        if escribe_interruptor and not self._state.adding:
            # La fila se lee bloqueada y se escribe en la misma transacción para
            # que dos cambios a la vez no lean los dos el estado anterior.
            with transaction.atomic():
                antes = (
                    type(self)
                    .objects.select_for_update()
                    .filter(pk=1)
                    .values_list("customer_ordering_enabled", flat=True)
                    .first()
                )
                if antes is not None and antes != self.customer_ordering_enabled:
                    self.ordering_changed_at = timezone.now()
                    if update_fields is not None:
                        kwargs["update_fields"] = list(update_fields) + ["ordering_changed_at"]
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    def eta_label(self):
        """Cuánto nos demoramos, en palabras, para decírselo a un cliente.

        Nunca promete una hora exacta: el local no tiene forma de saber cuánto
        va a tardar este pedido en concreto y un minuto prometido es un minuto
        reclamado. Con los dos extremos iguales sale un solo número.
        """
        bajo, alto = sorted((self.eta_min_minutes, self.eta_max_minutes))
        if bajo == alto:
            return f"unos {bajo} minutos"
        return f"de {bajo} a {alto} minutos"

    def reopening_hint(self):
        """Cuándo volvemos a abrir, en palabras, para un cliente que escribe cerrados.

        La apertura es manual y la hora real varía (los domingos suelen abrir
        antes), así que el texto nunca promete: dice "normalmente".

        Frostbyte abre todos los días, así que "mañana" solo es cierto cuando la
        jornada de hoy ya se acabó. Mientras no hayamos abierto hoy, el local
        está a punto de abrir aunque la hora habitual ya haya pasado: quien
        escribe a la 1:34 p. m. con la apertura a la 1:30 tiene que oír que
        falta un momentito, no que vuelva mañana.
        """
        ahora = timezone.localtime()
        hora = self.opening_time.strftime("%I:%M %p").lstrip("0").lower()
        hora = hora.replace("am", "a. m.").replace("pm", "p. m.")
        apertura = ahora.replace(
            hour=self.opening_time.hour,
            minute=self.opening_time.minute,
            second=0,
            microsecond=0,
        )
        if ahora < apertura:
            return f"hoy normalmente abrimos a las {hora}"
        if self.ya_cerro_la_jornada(ahora, apertura):
            return f"mañana normalmente abrimos a las {hora}"
        return (
            "estamos por abrir en cualquier momento: normalmente abrimos a las "
            f"{hora} y hoy todavía no hemos abierto"
        )

    def ya_cerro_la_jornada(self, ahora, apertura):
        """¿El local ya trabajó hoy y cerró, o todavía no ha abierto?

        Lo dice el último cambio de estado: si nos cerraron después de la hora
        de apertura de hoy, la jornada terminó. Si ese dato falta (nadie ha
        tocado el interruptor), se cae a un margen prudente: pasadas cuatro
        horas de la hora habitual sin abrir, hoy ya no se abre.
        """
        if self.status_changed_at is not None:
            return timezone.localtime(self.status_changed_at) >= apertura
        return ahora - apertura > timedelta(hours=4)

    @classmethod
    def load(cls):
        """Devuelve la única instancia de configuración, creándola si no existe."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class StoreStatusEvent(models.Model):
    """Cada vez que alguien abre o cierra el local.

    StoreSettings solo recuerda el último cambio; este registro guarda todos
    para saber a qué hora se abre y se cierra normalmente (ver
    analytics/schedule.py). Empezó a llenarse el 2026-10-11: antes de esa
    fecha no hay historial.
    """

    is_open = models.BooleanField(verbose_name="Abrió")
    created_at = models.DateTimeField(default=timezone.now, db_index=True, verbose_name="Fecha")
    changed_by = models.ForeignKey(
        "accounts.User",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="Cambiado por",
    )

    class Meta:
        ordering = ["created_at"]
        verbose_name = "Apertura o cierre del local"
        verbose_name_plural = "Aperturas y cierres del local"

    def __str__(self):
        accion = "Abrió" if self.is_open else "Cerró"
        return f"{accion} {timezone.localtime(self.created_at):%Y-%m-%d %H:%M}"
