from django.urls import path

from .views import ConfigView, SubscriptionView, TestView

urlpatterns = [
    path("config/", ConfigView.as_view(), name="push-config"),
    path("subscription/", SubscriptionView.as_view(), name="push-subscription"),
    path("test/", TestView.as_view(), name="push-test"),
]
