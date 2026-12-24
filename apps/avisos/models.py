import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

# Si nadie cierra el local desde el panel, el turno no queda abierto para siempre.
SHIFT_MAX = timedelta(hours=14)
# Pasado esto sin que nadie lo tome, el llamado se cierra solo.
CALL_EXPIRES = timedelta(minutes=10)


class PushSubscription(models.Model):
    """Un celular (navegador) del equipo que aceptó recibir avisos.

    La identidad es el ``endpoint``, la dirección que el navegador entrega al
    suscribirse. Si otra persona inicia sesión en el mismo celular, la
    suscripción pasa a ser suya.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_subscriptions",
        verbose_name="Usuario",
    )
    endpoint = models.CharField("Dirección de envío", max_length=1000, unique=True)
    p256dh = models.CharField("Llave pública del navegador", max_length=200)
    auth = models.CharField("Secreto del navegador", max_length=100)
    user_agent = models.CharField("Dispositivo", max_length=300, blank=True)
    created_at = models.DateTimeField("Creada", auto_now_add=True)
    updated_at = models.DateTimeField("Actualizada", auto_now=True)
    last_sent_at = models.DateTimeField("Último envío aceptado", null=True, blank=True)

    class Meta:
        verbose_name = "Suscripción a avisos"
        verbose_name_plural = "Suscripciones a avisos"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user} · {self.user_agent[:40] or 'dispositivo'}"


class Shift(models.Model):
    """Turno de una persona del equipo. Solo quien está en turno recibe llamados."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="shifts",
        verbose_name="Usuario",
    )
    started_at = models.DateTimeField("Empezó", default=timezone.now)
    ended_at = models.DateTimeField("Terminó", null=True, blank=True)

    class Meta:
        verbose_name = "Turno"
        verbose_name_plural = "Turnos"
        ordering = ["-started_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(ended_at__isnull=True),
                name="avisos_un_turno_abierto_por_persona",
            )
        ]

    def __str__(self):
        return f"{self.user} · {timezone.localtime(self.started_at):%Y-%m-%d %H:%M}"

    @classmethod
    def active(cls):
        # El rol se mira aquí y no solo al empezar: puede cambiar a mitad de turno.
        return cls.objects.filter(
            models.Q(user__role__in=["admin", "employee"]) | models.Q(user__is_superuser=True),
            ended_at__isnull=True,
            started_at__gt=timezone.now() - SHIFT_MAX,
            user__is_active=True,
        )


class TableCall(models.Model):
    """Una mesa pidió atención. Lo toma la primera persona que toca "Voy".

    El cliente no tiene sesión: con el id consulta el estado, y solo quien lo
    pidió recibe la ``cancel_key`` que permite cancelarlo.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    table = models.ForeignKey(
        "orders.Table",
        on_delete=models.CASCADE,
        related_name="calls",
        verbose_name="Mesa",
    )
    cancel_key = models.UUIDField(default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField("Pedido", default=timezone.now, db_index=True)
    rounds = models.PositiveSmallIntegerField("Veces avisado", default=0)
    next_notify_at = models.DateTimeField("Próximo aviso", null=True, blank=True)
    taken_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="table_calls",
        verbose_name="Quién va",
    )
    # Cerrado = alguien va, el cliente canceló o venció. ``taken_at`` los distingue.
    taken_at = models.DateTimeField("Tomado", null=True, blank=True)
    closed_at = models.DateTimeField("Cerrado", null=True, blank=True)

    class Meta:
        verbose_name = "Llamado de mesa"
        verbose_name_plural = "Llamados de mesa"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["table"],
                condition=models.Q(closed_at__isnull=True),
                name="avisos_un_llamado_abierto_por_mesa",
            )
        ]

    def __str__(self):
        return f"{self.table} · {timezone.localtime(self.created_at):%Y-%m-%d %H:%M}"

    @property
    def status(self):
        if self.taken_at:
            return "taken"
        if self.closed_at or self.created_at <= timezone.now() - CALL_EXPIRES:
            return "closed"
        return "waiting"

    @property
    def tag(self):
        """Etiqueta del aviso: la misma en todos los celulares y repeticiones."""
        return f"mesa-{self.pk}"

    @classmethod
    def waiting(cls):
        return cls.objects.filter(
            closed_at__isnull=True, created_at__gt=timezone.now() - CALL_EXPIRES
        )

    @classmethod
    def close_expired(cls):
        now = timezone.now()
        cls.objects.filter(closed_at__isnull=True, created_at__lte=now - CALL_EXPIRES).update(
            closed_at=now, next_notify_at=None
        )
