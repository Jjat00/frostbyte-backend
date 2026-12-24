from django.contrib import admin

from .models import PushSubscription, Shift, TableCall


@admin.register(PushSubscription)
class PushSubscriptionAdmin(admin.ModelAdmin):
    list_display = ("user", "user_agent", "created_at", "last_sent_at")
    list_select_related = ("user",)
    # El endpoint y sus llaves permiten escribirle a ese celular: no se muestran.
    exclude = ("endpoint", "p256dh", "auth")
    readonly_fields = ("user", "user_agent", "created_at", "updated_at", "last_sent_at")

    def has_add_permission(self, request):
        return False


@admin.register(Shift)
class ShiftAdmin(admin.ModelAdmin):
    list_display = ("user", "started_at", "ended_at")
    list_select_related = ("user",)


@admin.register(TableCall)
class TableCallAdmin(admin.ModelAdmin):
    list_display = ("table", "created_at", "rounds", "taken_by", "taken_at", "closed_at")
    list_select_related = ("table", "taken_by")
    list_filter = ("table__floor",)
