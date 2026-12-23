from django.contrib import admin

from .models import PushSubscription


@admin.register(PushSubscription)
class PushSubscriptionAdmin(admin.ModelAdmin):
    list_display = ("user", "user_agent", "created_at", "last_sent_at")
    list_select_related = ("user",)
    # El endpoint y sus llaves permiten escribirle a ese celular: no se muestran.
    exclude = ("endpoint", "p256dh", "auth")
    readonly_fields = ("user", "user_agent", "created_at", "updated_at", "last_sent_at")

    def has_add_permission(self, request):
        return False
