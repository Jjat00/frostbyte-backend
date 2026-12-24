from django.urls import path

from .views_calls import (
    AvailabilityView,
    CreateCallView,
    PublicCallView,
    ShiftView,
    TakeCallView,
    TeamView,
)

urlpatterns = [
    # Cliente en la mesa, sin sesión
    path("", CreateCallView.as_view(), name="table-call-create"),
    path("availability/", AvailabilityView.as_view(), name="table-call-availability"),
    path("<uuid:pk>/", PublicCallView.as_view(), name="table-call-detail"),
    # Equipo
    path("team/", TeamView.as_view(), name="table-call-team"),
    path("shift/", ShiftView.as_view(), name="table-call-shift"),
    path("<uuid:pk>/take/", TakeCallView.as_view(), name="table-call-take"),
]
