"""Los registros que pide la autoridad sanitaria (IDSN) en una visita.

La Res. 2674 de 2013 pide que el local demuestre, con registros, que controla
temperaturas, limpieza, salud y capacitación de quienes manipulan alimentos,
recepción de materias primas y los mantenimientos (tanque de agua, plagas).
Aquí vive todo eso para que el equipo lo anote desde el panel o por WhatsApp
y la planilla salga impresa el día de la visita.

Los soportes en papel (certificados médicos, certificados de fumigación) NO se
suben: el almacenamiento de imágenes del proyecto es público y un certificado
médico es un dato de salud. La app guarda las fechas y avisa los vencimientos;
el papel va a la carpeta física.
"""

from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone


class EquipoFrio(models.Model):
    """Una nevera o un congelador cuya temperatura se anota."""

    class Tipo(models.TextChoices):
        NEVERA = "nevera", "Nevera"
        CONGELADOR = "congelador", "Congelador"

    # Rangos aceptables por defecto (°C). Nevera: se ajusta a 4 °C y se acepta
    # de 2 a 6. Congelador: -18 °C o menos.
    RANGOS = {
        Tipo.NEVERA: (Decimal("2"), Decimal("6")),
        Tipo.CONGELADOR: (Decimal("-30"), Decimal("-18")),
    }

    nombre = models.CharField(max_length=80, unique=True, verbose_name="Nombre")
    tipo = models.CharField(max_length=20, choices=Tipo.choices, default=Tipo.NEVERA)
    piso = models.PositiveSmallIntegerField(default=2, verbose_name="Piso")
    temp_min = models.DecimalField(
        max_digits=4, decimal_places=1, null=True, blank=True, verbose_name="Mínima aceptable (°C)"
    )
    temp_max = models.DecimalField(
        max_digits=4, decimal_places=1, null=True, blank=True, verbose_name="Máxima aceptable (°C)"
    )
    activo = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Equipo de frío"
        verbose_name_plural = "Equipos de frío"
        ordering = ["piso", "nombre"]

    def __str__(self):
        return self.nombre

    def save(self, *args, **kwargs):
        minimo, maximo = self.RANGOS.get(self.tipo, (None, None))
        if self.temp_min is None:
            self.temp_min = minimo
        if self.temp_max is None:
            self.temp_max = maximo
        super().save(*args, **kwargs)

    def fuera_de_rango(self, temperatura):
        temperatura = Decimal(str(temperatura))
        return temperatura < self.temp_min or temperatura > self.temp_max


class Origen(models.TextChoices):
    PANEL = "panel", "Panel"
    WHATSAPP = "whatsapp", "WhatsApp"


class RegistroTemperatura(models.Model):
    class Momento(models.TextChoices):
        APERTURA = "apertura", "Al abrir"
        CIERRE = "cierre", "Al cerrar"
        OTRO = "otro", "Otra hora"

    equipo = models.ForeignKey(EquipoFrio, on_delete=models.PROTECT, related_name="registros")
    temperatura = models.DecimalField(max_digits=4, decimal_places=1, verbose_name="Temperatura (°C)")
    momento = models.CharField(max_length=20, choices=Momento.choices, default=Momento.OTRO)
    fuera_de_rango = models.BooleanField(default=False, editable=False)
    accion_correctiva = models.TextField(blank=True, verbose_name="Acción si estaba fuera de rango")
    registrado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    registrado_por_nombre = models.CharField(max_length=120, blank=True)
    # Quién lo anotó por WhatsApp: solo esa persona completa la acción de su
    # propia lectura; corregir lo de otro es del admin, desde el panel.
    contacto = models.ForeignKey(
        "whatsapp.WhatsAppContact", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    origen = models.CharField(max_length=20, choices=Origen.choices, default=Origen.PANEL)
    registrado_en = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Registro de temperatura"
        verbose_name_plural = "Registros de temperatura"
        ordering = ["-registrado_en"]

    def save(self, *args, **kwargs):
        self.fuera_de_rango = self.equipo.fuera_de_rango(self.temperatura)
        super().save(*args, **kwargs)


class Frecuencia(models.TextChoices):
    DIARIA = "diaria", "Diaria"
    SEMANAL = "semanal", "Semanal"
    QUINCENAL = "quincenal", "Quincenal"
    MENSUAL = "mensual", "Mensual"


# El día de trabajo va de 6:00 a. m. a 6:00 a. m. (igual que analítica y los
# resúmenes al dueño): el local cierra pasada la medianoche, y la temperatura
# de cierre anotada a la 1 a. m. es la de la noche anterior, no la apertura
# del día siguiente.
INICIO_JORNADA = 6


def jornada_de(momento=None):
    """La fecha de la jornada a la que pertenece un instante (hora de Colombia)."""
    local = timezone.localtime(momento or timezone.now())
    return (local - timedelta(hours=INICIO_JORNADA)).date()


def inicio_jornada(fecha):
    """Cuándo empieza la jornada de esa fecha: a las 6:00 a. m. de ese día."""
    return timezone.make_aware(datetime.combine(fecha, time(INICIO_JORNADA)))


def inicio_del_periodo(frecuencia, ahora=None):
    """La jornada con la que empieza el periodo actual de una tarea."""
    hoy = jornada_de(ahora)
    if frecuencia == Frecuencia.SEMANAL:
        inicio = hoy - timedelta(days=hoy.weekday())
    elif frecuencia == Frecuencia.QUINCENAL:
        inicio = hoy.replace(day=1 if hoy.day <= 15 else 16)
    elif frecuencia == Frecuencia.MENSUAL:
        inicio = hoy.replace(day=1)
    else:
        inicio = hoy
    return inicio


class TareaLimpieza(models.Model):
    """Qué se limpia, con qué y cada cuánto (programa de limpieza y desinfección)."""

    area = models.CharField(max_length=80, verbose_name="Área")
    nombre = models.CharField(max_length=120, verbose_name="Qué se limpia")
    procedimiento = models.TextField(blank=True)
    producto = models.CharField(max_length=120, blank=True)
    concentracion = models.CharField(max_length=80, blank=True, verbose_name="Concentración")
    frecuencia = models.CharField(max_length=20, choices=Frecuencia.choices, default=Frecuencia.DIARIA)
    orden = models.PositiveSmallIntegerField(default=0)
    activa = models.BooleanField(default=True)
    # Desde cuándo existe: una tarea nueva no cuenta como atrasada antes.
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        verbose_name = "Tarea de limpieza"
        verbose_name_plural = "Tareas de limpieza"
        ordering = ["orden", "area", "nombre"]

    def __str__(self):
        return f"{self.area}: {self.nombre}"


class RegistroLimpieza(models.Model):
    tarea = models.ForeignKey(TareaLimpieza, on_delete=models.PROTECT, related_name="registros")
    observaciones = models.TextField(blank=True)
    hecho_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    hecho_por_nombre = models.CharField(max_length=120, blank=True)
    origen = models.CharField(max_length=20, choices=Origen.choices, default=Origen.PANEL)
    hecho_en = models.DateTimeField(default=timezone.now)
    # Cuándo se anotó: si es días después de hecho_en, se anotó tarde.
    anotado_en = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        verbose_name = "Registro de limpieza"
        verbose_name_plural = "Registros de limpieza"
        ordering = ["-hecho_en"]


class Manipulador(models.Model):
    """Persona que prepara o sirve alimentos y bebidas."""

    nombre = models.CharField(max_length=120)
    cedula = models.CharField(max_length=20, blank=True)
    cargo = models.CharField(max_length=80, blank=True, default="Auxiliar de barra, cocina y servicio")
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    activo = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Manipulador de alimentos"
        verbose_name_plural = "Manipuladores de alimentos"
        ordering = ["nombre"]

    def __str__(self):
        return self.nombre


class DocumentoPersonal(models.Model):
    """Certificado médico, curso de manipulación o entrega de dotación."""

    class Tipo(models.TextChoices):
        CERTIFICADO_MEDICO = "certificado_medico", "Certificado médico"
        CURSO_MANIPULACION = "curso_manipulacion", "Curso de manipulación de alimentos"
        DOTACION = "dotacion", "Entrega de dotación"

    # Cuándo toca de nuevo si no se dice otra cosa. Médico: cada año (Res.
    # 2674, art. 11). Curso: se refuerza cada año. Dotación: cada 4 meses
    # (Código Sustantivo del Trabajo, art. 230).
    VIGENCIA_DIAS = {
        Tipo.CERTIFICADO_MEDICO: 365,
        Tipo.CURSO_MANIPULACION: 365,
        Tipo.DOTACION: 120,
    }

    manipulador = models.ForeignKey(Manipulador, on_delete=models.CASCADE, related_name="documentos")
    tipo = models.CharField(max_length=30, choices=Tipo.choices)
    fecha = models.DateField(verbose_name="Fecha de expedición o entrega")
    vence = models.DateField(null=True, blank=True)
    entidad = models.CharField(max_length=120, blank=True, verbose_name="Quién lo expide")
    detalle = models.TextField(blank=True, verbose_name="Detalle (qué se entregó, exámenes)")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Documento del personal"
        verbose_name_plural = "Documentos del personal"
        ordering = ["-fecha"]

    def save(self, *args, **kwargs):
        if self.vence is None and self.fecha:
            self.vence = self.fecha + timedelta(days=self.VIGENCIA_DIAS[self.tipo])
        super().save(*args, **kwargs)


class SesionCapacitacion(models.Model):
    tema = models.CharField(max_length=200)
    fecha = models.DateField()
    duracion_horas = models.DecimalField(max_digits=4, decimal_places=1, default=Decimal("1"))
    dictada_por = models.CharField(max_length=120, blank=True)
    evaluacion = models.TextField(blank=True, verbose_name="Cómo se evaluó")
    asistentes = models.ManyToManyField(Manipulador, blank=True, related_name="capacitaciones")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Sesión de capacitación"
        verbose_name_plural = "Sesiones de capacitación"
        ordering = ["-fecha"]


class Mantenimiento(models.Model):
    """Algo que se hace cada tantos días: lavar el tanque, fumigar, probar la alarma."""

    clave = models.SlugField(max_length=40, unique=True)
    nombre = models.CharField(max_length=120)
    frecuencia_dias = models.PositiveIntegerField()
    descripcion = models.TextField(blank=True)
    activo = models.BooleanField(default=True)
    orden = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = "Mantenimiento"
        verbose_name_plural = "Mantenimientos"
        ordering = ["orden", "nombre"]

    def __str__(self):
        return self.nombre

    def ultimo(self):
        hoy = timezone.localdate()
        return self.registros.filter(fecha__lte=hoy).order_by("-fecha", "-id").first()

    def proxima_fecha(self):
        ultimo = self.ultimo()
        if ultimo is None:
            return None
        return ultimo.fecha + timedelta(days=self.frecuencia_dias)


class RegistroMantenimiento(models.Model):
    mantenimiento = models.ForeignKey(Mantenimiento, on_delete=models.PROTECT, related_name="registros")
    fecha = models.DateField()
    realizado_por = models.CharField(max_length=160, blank=True, verbose_name="Persona o empresa")
    detalle = models.TextField(blank=True, verbose_name="Productos, concentración, observaciones")
    registrado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Registro de mantenimiento"
        verbose_name_plural = "Registros de mantenimiento"
        ordering = ["-fecha", "-id"]


class AvisoSanidad(models.Model):
    """Recordatorio de Sanidad ya enviado a la barra (ver recordatorios.py).

    Uno por jornada y tipo: el vigía revisa cada minuto si toca, y un
    reinicio justo después de enviar no puede mandarlo otra vez.
    """

    class Tipo(models.TextChoices):
        APERTURA = "apertura", "Al abrir"
        CIERRE = "cierre", "Al cerrar"

    class Estado(models.TextChoices):
        ENVIANDO = "enviando", "Enviando"
        ENVIADO = "enviado", "Enviado"
        FALLIDO = "fallido", "Falló"
        INNECESARIO = "innecesario", "Ya no hacía falta"

    jornada = models.DateField()
    tipo = models.CharField(max_length=20, choices=Tipo.choices)
    texto = models.TextField(blank=True)
    # El instante que dispara el aviso: la apertura vigente o el cierre.
    momento = models.DateTimeField(null=True, blank=True)
    # La fila reserva el envío (única por jornada y tipo); el estado dice si
    # llegó. Uno fallido, o uno que quedó "enviando" porque el proceso murió,
    # se reintenta en el siguiente barrido, solo a quien no le llegó.
    estado = models.CharField(max_length=20, choices=Estado.choices, default=Estado.ENVIANDO)
    entregados = models.CharField(max_length=300, blank=True, default="")
    intentos = models.PositiveSmallIntegerField(default=0)
    intentado_en = models.DateTimeField(default=timezone.now)
    enviado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Recordatorio de Sanidad enviado"
        verbose_name_plural = "Recordatorios de Sanidad enviados"
        constraints = [
            models.UniqueConstraint(fields=["jornada", "tipo"], name="aviso_sanidad_uno_por_jornada")
        ]

    def __str__(self):
        return f"{self.get_tipo_display()} {self.jornada}"
