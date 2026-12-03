"""Optional Django admin: registered only when NARADA["ADMIN"] is true."""

from django.contrib import admin, messages

from . import conf, suppression
from .models import (
    Attempt,
    DailyStat,
    Delivery,
    DeliveryEvent,
    MailingChunk,
    MailingRecord,
    Message,
    ProviderState,
    Suppression,
    SuppressionSync,
)


class ReadOnlyAdmin(admin.ModelAdmin):
    """The log is evidence: it is looked at, not edited."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ReadOnlyInline(admin.TabularInline):
    extra = 0
    can_delete = False
    show_change_link = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class AttemptInline(ReadOnlyInline):
    model = Attempt
    fields = ("number", "provider", "result", "status_code", "error_detail", "duration_ms", "started_at")


class EventInline(ReadOnlyInline):
    model = DeliveryEvent
    fields = ("created_at", "provider", "event_type", "reject_reason", "recipient", "description")


class DeliveryInline(ReadOnlyInline):
    model = Delivery
    fields = ("recipient", "kind", "state", "outcome", "provider", "attempts_count", "updated_at")
    show_change_link = True


class MessageAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "subject", "route", "sender", "reference", "finished_ok")
    list_filter = ("route", "finished_ok", "urgent")
    search_fields = ("uid", "subject", "reference", "dedupe_key")
    date_hierarchy = "created_at"
    inlines = [DeliveryInline]


class DeliveryAdmin(ReadOnlyAdmin):
    list_display = ("updated_at", "recipient", "state", "outcome", "provider", "attempts_count", "route")
    list_filter = ("state", "outcome", "provider", "kind", "message__route")
    search_fields = ("recipient", "correlation_id", "provider_message_id", "message__reference")
    list_select_related = ("message",)
    date_hierarchy = "updated_at"
    inlines = [AttemptInline, EventInline]

    @admin.display(ordering="message__route")
    def route(self, obj):
        return obj.message.route


class SuppressionAdmin(admin.ModelAdmin):
    list_display = ("email", "active", "reason", "source", "actor", "created_at", "removed_at")
    list_filter = ("active", "reason", "source")
    search_fields = ("email", "note")
    fields = ("email", "reason", "note")
    actions = ["unsuppress_selected"]

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        # Removal goes through unsuppress(), which keeps the history.
        return False

    def save_model(self, request, obj, form, change):
        suppression.suppress(
            obj.email,
            reason=obj.reason,
            source="admin",
            actor=str(request.user),
            note=obj.note,
        )

    @admin.action(description="Allow sending again to the selected addresses")
    def unsuppress_selected(self, request, queryset):
        done = 0
        for row in queryset.filter(active=True):
            # Provider calls are left to the sweep so the page does not wait.
            done += suppression.unsuppress(row.email, actor=str(request.user), push=False)
        self.message_user(request, f"{done} address(es) allowed again.", messages.SUCCESS)


class ProviderStateAdmin(ReadOnlyAdmin):
    list_display = ("name", "consecutive_failures", "open_until", "account_strikes", "reason", "updated_at")
    actions = ["close_breaker"]

    @admin.action(description="Close the breaker: try the selected providers again now")
    def close_breaker(self, request, queryset):
        count = queryset.update(
            consecutive_failures=0, open_until=None, account_strikes=0, probing_since=None, reason=""
        )
        self.message_user(request, f"{count} provider(s) reopened.", messages.SUCCESS)


class DailyStatAdmin(ReadOnlyAdmin):
    list_display = (
        "day", "provider", "route", "sent", "failed", "failovers", "doubtful",
        "delivered", "bounced", "complained", "suppressed", "blocked", "expired",
    )
    list_filter = ("provider", "route")
    date_hierarchy = "day"


class SuppressionSyncAdmin(ReadOnlyAdmin):
    list_display = ("updated_at", "email", "provider", "action", "state", "attempts", "last_error")
    list_filter = ("state", "action", "provider")
    search_fields = ("email",)


class ChunkInline(ReadOnlyInline):
    model = MailingChunk
    fields = ("created_at", "provider", "state", "size", "accepted", "requests", "duration_ms")


class MailingAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "uid", "route", "reference", "total", "preferred_provider")
    list_filter = ("route",)
    search_fields = ("uid", "reference", "dedupe_key")
    date_hierarchy = "created_at"
    inlines = [ChunkInline]


if conf.get("ADMIN"):
    admin.site.register(MailingRecord, MailingAdmin)
    admin.site.register(Message, MessageAdmin)
    admin.site.register(Delivery, DeliveryAdmin)
    admin.site.register(Suppression, SuppressionAdmin)
    admin.site.register(ProviderState, ProviderStateAdmin)
    admin.site.register(DailyStat, DailyStatAdmin)
    admin.site.register(SuppressionSync, SuppressionSyncAdmin)
