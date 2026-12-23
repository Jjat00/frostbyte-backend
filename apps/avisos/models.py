from django.conf import settings
from django.db import models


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
