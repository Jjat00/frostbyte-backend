from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register(r"equipos", views.EquipoFrioViewSet, basename="sanidad-equipo")
router.register(r"temperaturas", views.RegistroTemperaturaViewSet, basename="sanidad-temperatura")
router.register(r"tareas", views.TareaLimpiezaViewSet, basename="sanidad-tarea")
router.register(r"limpiezas", views.RegistroLimpiezaViewSet, basename="sanidad-limpieza")
router.register(r"manipuladores", views.ManipuladorViewSet, basename="sanidad-manipulador")
router.register(r"documentos", views.DocumentoPersonalViewSet, basename="sanidad-documento")
router.register(r"capacitaciones", views.SesionCapacitacionViewSet, basename="sanidad-capacitacion")
router.register(r"mantenimientos", views.MantenimientoViewSet, basename="sanidad-mantenimiento")
router.register(
    r"mantenimientos-registros", views.RegistroMantenimientoViewSet, basename="sanidad-mantenimiento-registro"
)

urlpatterns = [
    path("resumen/", views.resumen, name="sanidad-resumen"),
    path("planillas/recepcion/", views.planilla_recepcion, name="sanidad-planilla-recepcion"),
    path("", include(router.urls)),
]
