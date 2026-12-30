from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User

from . import irm_schedule, session_index

from .models import (
    QuietFlag,
    RouteAction,
    TelemetryLift,
    RouteContact,
    EmailRoute, EvidenceCapture, MaintenanceWindow, MonitoredSource, StatusPage,
    Annotation,
    ErrorSpan,
    Case,
    FeedDelivery,
    FeedReply,
    FeedSubscriber,
    SupplierFeed,
    Timer,
    TimerChange,
    OAuthClient,
    OAuthToken,
    OnCallShift,
    OperatingModeWindow,
    SessionCheck,
    TimelineEvent,
    Transition,
    TriageDecision,
    WebhookDelivery,
    WebhookSubscription,
)


class TransitionInline(admin.TabularInline):
    model = Transition
    extra = 0
    readonly_fields = [f.name for f in Transition._meta.fields]
    can_delete = False  # append-only audit (spec §3)


@admin.register(Case)
class CaseAdmin(admin.ModelAdmin):
    list_display = ["number", "title", "stage", "current_tier", "acknowledged_at", "created_at"]
    list_filter = ["stage", "current_tier", "source", "needs_review"]
    search_fields = ["number", "title", "dedupe_key"]
    inlines = [TransitionInline]


@admin.register(FeedSubscriber)
class FeedSubscriberAdmin(admin.ModelAdmin):
    """Status-feed subscribers (ADR-078). The key isn't shown: `manage.py feed_key <slug> --write`."""
    list_display = ["name", "slug", "customers", "active", "rotated_at"]
    list_filter = ["active"]
    exclude = ["secret"]
    readonly_fields = ["rotated_at"]


@admin.register(FeedDelivery)
class FeedDeliveryAdmin(admin.ModelAdmin):
    list_display = ["subscriber", "communication", "kind", "delivered_at"]
    list_filter = ["subscriber", "kind"]
    readonly_fields = [f.name for f in FeedDelivery._meta.fields]

    def has_add_permission(self, request):
        return False  # written only by sending a communication


@admin.register(SupplierFeed)
class SupplierFeedAdmin(admin.ModelAdmin):
    """Suppliers Watch follows over MCP Events (ADR-082). The token lives in the environment, never here."""
    list_display = ["name", "supplier", "event", "active", "last_polled_at", "last_error"]
    list_filter = ["active", "supplier"]
    readonly_fields = ["cursor", "next_poll_at", "last_polled_at", "last_error"]


@admin.register(FeedReply)
class FeedReplyAdmin(admin.ModelAdmin):
    """What subscribers told us (ADR-079). Written only through the feed's API and MCP tools."""
    list_display = ["subscriber", "case", "kind", "verify", "verdict", "created_at"]
    list_filter = ["subscriber", "kind", "verdict"]
    readonly_fields = [f.name for f in FeedReply._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(Transition)
class TransitionAdmin(admin.ModelAdmin):
    list_display = ["case", "from_tier", "to_tier", "to_status", "actor", "at"]
    list_filter = ["to_status", "to_tier", "actor"]


@admin.register(TimelineEvent)
class TimelineEventAdmin(admin.ModelAdmin):
    list_display = ["record", "type", "actor", "occurred_at"]  # 'record' is the GFK target (ADR-031)
    list_filter = ["type", "content_type"]
    search_fields = ["object_id", "actor", "body"]


@admin.register(Annotation)
class AnnotationAdmin(admin.ModelAdmin):
    list_display = ["content_type", "object_id", "tag", "author", "created_at"]
    list_filter = ["tag", "content_type"]
    search_fields = ["body"]


@admin.register(OnCallShift)
class OnCallShiftAdmin(admin.ModelAdmin):
    list_display = ["tier", "user", "starts_at", "ends_at", "source"]
    list_filter = ["tier", "source", "user"]

    # ADR-066 §7: with the IRM copy on, the rota is edited in IRM; the admin only reads it.
    def has_add_permission(self, request):
        return not irm_schedule.enabled() and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return not irm_schedule.enabled() and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return not irm_schedule.enabled() and super().has_delete_permission(request, obj)


class ErrorSpanInline(admin.TabularInline):
    model = ErrorSpan
    extra = 0
    readonly_fields = [f.name for f in ErrorSpan._meta.fields]
    can_delete = False


@admin.register(SessionCheck)
class SessionCheckAdmin(admin.ModelAdmin):
    list_display = ["id", "subject_kind", "status", "verdict", "source", "created_at"]
    list_filter = ["subject_kind", "status", "source"]
    search_fields = ["subject_hash"]
    inlines = [ErrorSpanInline]


@admin.register(OAuthClient)
class OAuthClientAdmin(admin.ModelAdmin):
    """Deactivating a client is the kill switch for every token it issued (ADR-038)."""
    list_display = ["name", "client_id", "is_active", "created_at"]
    list_filter = ["is_active"]
    readonly_fields = ["client_id", "client_secret_hash"]


@admin.register(OAuthToken)
class OAuthTokenAdmin(admin.ModelAdmin):
    list_display = ["user", "client", "scope", "revoked", "access_expires_at", "created_at"]
    list_filter = ["revoked", "client"]
    readonly_fields = [f.name for f in OAuthToken._meta.fields]


@admin.register(OperatingModeWindow)
class OperatingModeWindowAdmin(admin.ModelAdmin):
    """The v1 admin-only race-mode toggle (ADR-035): open/close windows here until the
    working surface grows a control."""
    list_display = ["mode", "actor", "reason", "started_at", "ended_at"]
    list_filter = ["mode"]


@admin.register(TriageDecision)
class TriageDecisionAdmin(admin.ModelAdmin):
    """Append-only (ADR-036) — the escalation-correctness audit trail; read-only in admin."""
    list_display = [
        "case", "verdict", "responsibility", "fault_domain", "disposition", "mode",
        "actor", "provider", "created_at",
    ]
    list_filter = ["verdict", "responsibility", "fault_domain", "disposition", "provider"]
    readonly_fields = [f.name for f in TriageDecision._meta.fields]

    def has_delete_permission(self, request, obj=None):
        return False  # append-only audit (ADR-036)


@admin.register(WebhookSubscription)
class WebhookSubscriptionAdmin(admin.ModelAdmin):
    list_display = ["id", "url", "active", "description", "created_at"]
    list_filter = ["active"]
    search_fields = ["url", "description"]


@admin.register(WebhookDelivery)
class WebhookDeliveryAdmin(admin.ModelAdmin):
    list_display = ["event_type", "subscription", "status", "status_code", "attempts", "created_at"]
    list_filter = ["status", "event_type"]
    readonly_fields = [f.name for f in WebhookDelivery._meta.fields]


@admin.action(description="Force sign-out (revoke all sessions)")
def force_sign_out(modeladmin, request, queryset):
    """Superuser force-logout (ADR-008): revoke every session of the selected users."""
    total = sum(session_index.flush(user) for user in queryset)
    modeladmin.message_user(request, f"Signed out {total} session(s) across {queryset.count()} user(s).")


@admin.register(EmailRoute)
class EmailRouteAdmin(admin.ModelAdmin):
    list_display = ("sender", "customer", "service", "supplier", "active")
    search_fields = ("sender", "customer", "supplier")


@admin.register(StatusPage)
class StatusPageAdmin(admin.ModelAdmin):
    list_display = ("supplier", "host", "active")
    readonly_fields = ("webhook_token",)


@admin.register(EvidenceCapture)
class EvidenceCaptureAdmin(admin.ModelAdmin):
    list_display = ("url", "state", "requested_at", "captured_at")
    readonly_fields = ("url", "final_url", "state", "error", "captured_at")


@admin.register(MonitoredSource)
class MonitoredSourceAdmin(admin.ModelAdmin):
    list_display = ("name", "max_silence_minutes", "last_seen_at", "silent_since", "active")
    readonly_fields = ("token", "last_seen_at", "silent_since")


@admin.register(MaintenanceWindow)
class MaintenanceWindowAdmin(admin.ModelAdmin):
    list_display = ("starts_at", "ends_at", "supplier", "customer", "service", "reason")


admin.site.unregister(User)


@admin.register(User)
class WatchUserAdmin(UserAdmin):
    actions = [force_sign_out]


@admin.register(Timer)
class TimerAdmin(admin.ModelAdmin):
    list_display = ["key", "highway_seconds", "race_seconds", "updated_by", "updated_at"]
    readonly_fields = ["key", "highway_seconds", "race_seconds", "updated_by", "updated_at"]  # edit on /ui/timers/ (audited)


@admin.register(TimerChange)
class TimerChangeAdmin(admin.ModelAdmin):
    list_display = ["timer", "old_highway", "new_highway", "old_race", "new_race", "changed_by", "reason", "at"]

    def has_change_permission(self, request, obj=None):
        return False  # the audit trail is append-only


@admin.register(RouteContact)
class RouteContactAdmin(admin.ModelAdmin):
    """Who the answer's routes tell (ADR-086): one row per supplier or client, matched by name."""
    list_display = ["kind", "name", "min_impact", "active"]
    list_filter = ["kind", "active"]
    search_fields = ["name"]


@admin.register(RouteAction)
class RouteActionAdmin(admin.ModelAdmin):
    """The answer's routes (ADR-086). Read-only here: people decide them on the case, over MCP or with wt."""
    list_display = ["case", "kind", "state", "deadline", "ref"]
    list_filter = ["kind", "state"]
    readonly_fields = [f.name for f in RouteAction._meta.fields]

    def has_add_permission(self, request):
        return False



@admin.register(QuietFlag)
class QuietFlagAdmin(admin.ModelAdmin):
    """Each service's telemetry quiet-mode flag (ADR-088): which provider holds it, and its lifted value."""
    list_display = ["service", "provider", "flag_key", "environment", "lifted_value", "active"]
    list_filter = ["provider", "active"]
    search_fields = ["service", "flag_key"]


@admin.register(TelemetryLift)
class TelemetryLiftAdmin(admin.ModelAdmin):
    """Quiet-mode lifts (ADR-088). Read-only here: lift and restore on the case, over MCP or with wt."""
    list_display = ["case", "quiet_flag", "state", "lifted_at", "hard_limit_at", "ended_at"]
    list_filter = ["state"]
    readonly_fields = [f.name for f in TelemetryLift._meta.fields]

    def has_add_permission(self, request):
        return False
