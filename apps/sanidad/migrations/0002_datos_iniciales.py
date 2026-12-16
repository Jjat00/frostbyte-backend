"""Punto de partida: los mantenimientos y las tareas de limpieza del plan de
saneamiento, y la nevera de la barra del piso 2. Todo se puede editar o
desactivar desde el panel (Sanidad)."""

from django.db import migrations

MANTENIMIENTOS = [
    ("lavado-tanque", "Lavado y desinfección del tanque de agua potable", 180,
     "Decreto 1575 de 2007, art. 10. Empresa con certificado o procedimiento propio con planilla."),
    ("control-plagas", "Control de plagas con empresa autorizada", 90,
     "Res. 2674 de 2013, art. 26. Empresa con concepto sanitario favorable; guardar el certificado."),
    ("prueba-alarma", "Prueba de la alarma de emergencia", 30, "Res. 14861 de 1985, art. 52."),
    ("recarga-extintores", "Recarga o revisión de extintores", 365, "Fecha de vencimiento en la etiqueta del extintor."),
    ("simulacro", "Simulacro de evacuación", 365, "Plan de emergencias."),
]

DESINFECTANTE = "Detergente y desinfectante del plan de saneamiento"

TAREAS = [
    # (área, qué, frecuencia)
    ("Barra piso 2", "Mesones y superficies de preparación", "diaria"),
    ("Barra piso 2", "Licuadoras, jarras y utensilios", "diaria"),
    ("Salón", "Mesas y sillas de los pisos 2 y 3", "diaria"),
    ("Salón", "Pisos de los pisos 2 y 3", "diaria"),
    ("Baños", "Sanitarios, lavamanos y pisos", "diaria"),
    ("Cocina piso 3", "Freidora, mesones y utensilios de Frostbyte Food", "diaria"),
    ("Residuos", "Vaciar y lavar canecas", "diaria"),
    ("Equipos de frío", "Neveras y congeladores por dentro", "semanal"),
    ("Equipos de frío", "Depósito de agua de la nevera", "semanal"),
    ("Equipos de frío", "Máquina de hielo", "semanal"),
    ("Bodega", "Estantes, estibas y piso de la bodega", "semanal"),
    ("Escaleras", "Escalones y pasamanos", "semanal"),
    ("Plagas", "Revisión de rastros de plagas, anjeos y puertas", "semanal"),
    ("Áreas comunes", "Paredes, techos, lámparas y ventanas", "mensual"),
]


def crear(apps, schema_editor):
    Mantenimiento = apps.get_model("sanidad", "Mantenimiento")
    TareaLimpieza = apps.get_model("sanidad", "TareaLimpieza")
    EquipoFrio = apps.get_model("sanidad", "EquipoFrio")
    for orden, (clave, nombre, dias, descripcion) in enumerate(MANTENIMIENTOS):
        Mantenimiento.objects.get_or_create(
            clave=clave,
            defaults={"nombre": nombre, "frecuencia_dias": dias, "descripcion": descripcion, "orden": orden},
        )
    if not TareaLimpieza.objects.exists():
        for orden, (area, nombre, frecuencia) in enumerate(TAREAS):
            TareaLimpieza.objects.create(
                area=area, nombre=nombre, frecuencia=frecuencia, producto=DESINFECTANTE, orden=orden
            )
    # El modelo histórico no corre save(): el rango va explícito.
    EquipoFrio.objects.get_or_create(
        nombre="Nevera de la barra (piso 2)",
        defaults={"tipo": "nevera", "piso": 2, "temp_min": 2, "temp_max": 6},
    )


class Migration(migrations.Migration):
    dependencies = [("sanidad", "0001_initial")]
    operations = [migrations.RunPython(crear, migrations.RunPython.noop)]
