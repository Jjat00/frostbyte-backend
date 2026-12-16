from django.contrib import admin

from .models import (
    AvisoSanidad,
    DocumentoPersonal,
    EquipoFrio,
    Manipulador,
    Mantenimiento,
    RegistroLimpieza,
    RegistroMantenimiento,
    RegistroTemperatura,
    SesionCapacitacion,
    TareaLimpieza,
)

for modelo in (
    AvisoSanidad,
    EquipoFrio,
    RegistroTemperatura,
    TareaLimpieza,
    RegistroLimpieza,
    Manipulador,
    DocumentoPersonal,
    SesionCapacitacion,
    Mantenimiento,
    RegistroMantenimiento,
):
    admin.site.register(modelo)
