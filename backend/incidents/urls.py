from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import feed_api, operations_api
from .api_common import MeView
from .assessment_api import (
    AlertmanagerView,
    AssessmentIntakeView,
    CaseViewSet,
    EmailIntakeView,
    HeartbeatListView,
    HeartbeatView,
    SignalIntakeView,
    StatuspageView,
    SumoView,
    UptimeRobotView,
)
from .health import HealthView, StatusView, status_stream_view
from .views import (
    DigestIngestView,
    DigestListView,
    EnvStatusIngestView,
    EnvStatusReadView,
    IntakeWebhookView,
    ManualSessionCheckView,
    ReportCheckView,
    ReportIncidentView,
    SessionCheckWebhookView,
    WebhookEchoView,
)

router = DefaultRouter()
router.register("cases", CaseViewSet, basename="case")

urlpatterns = [
    path("", include(router.urls)),
    path("me", MeView.as_view(), name="me"),
    # The assessment workspace beyond the assessment itself (ADR-056).
    path("communications/pending/", operations_api.pending_reviews, name="api-communications-pending"),
    path("communications/<uuid:pk>/", operations_api.communication_detail, name="api-communication"),
    path("communications/<uuid:pk>/<str:name>/", operations_api.communication_action,
         name="api-communication-action"),
    path("engagements/<uuid:pk>/respond/", operations_api.engagement_respond,
         name="api-engagement-respond"),
    path("remediations/<uuid:pk>/", operations_api.remediation_update, name="api-remediation"),
    path("diagnostic-rules/", operations_api.diagnostic_rules, name="api-diagnostic-rules"),
    path("subject-areas/", operations_api.subject_areas, name="api-subject-areas"),
    path("outbox/", operations_api.outbox, name="api-outbox"),
    path("feed/", feed_api.feed_view, name="api-feed"),
    path("feed/answers/", feed_api.answers_view, name="api-feed-answers"),
    path("feed/messages/", feed_api.messages_view, name="api-feed-messages"),
    path("timers/", operations_api.timer_list, name="api-timers"),
    path("mode/", operations_api.mode, name="api-mode"),
    path("triage/autonomy/", operations_api.triage_autonomy, name="api-triage-autonomy"),
    path("triage/autonomy/overrides/<uuid:pk>/clear/", operations_api.triage_autonomy_clear,
         name="api-triage-autonomy-clear"),
    path("digest/", operations_api.t2_digest, name="api-t2-digest"),
    path("hooks/", operations_api.hook_list, name="api-hooks"),
    path("hooks/<uuid:pk>/", operations_api.hook_detail, name="api-hook"),
    path("mode/still-racing/", operations_api.mode_still_racing, name="api-mode-still-racing"),
    path("mode/suggestions/<uuid:pk>/dismiss/", operations_api.mode_dismiss, name="api-mode-dismiss"),
    path("timers/<str:key>/", operations_api.timer_update, name="api-timer"),
    path("reports/", operations_api.reports, name="api-reports"),
    path("maintenance/", operations_api.maintenance_windows, name="api-maintenance"),
    path("maintenance/<int:pk>/end/", operations_api.maintenance_end, name="api-maintenance-end"),
    path("intake/webhook", IntakeWebhookView.as_view(), name="intake-webhook"),
    path("assessments/intake", AssessmentIntakeView.as_view(), name="assessment-intake"),
    path("signals/intake", SignalIntakeView.as_view(), name="signal-intake"),
    path("email/inbound", EmailIntakeView.as_view(), name="email-inbound"),
    # Vendor adapters (ADR-065): payloads that can't be templated into the signal shape.
    path("signals/uptimerobot", UptimeRobotView.as_view(), name="signal-uptimerobot"),
    path("signals/alertmanager", AlertmanagerView.as_view(), name="signal-alertmanager"),
    path("signals/sumo", SumoView.as_view(), name="signal-sumo"),
    path("signals/statuspage/<str:token>", StatuspageView.as_view(), name="signal-statuspage"),
    path("heartbeats/", HeartbeatListView.as_view(), name="heartbeats"),
    path("heartbeats/<str:token>", HeartbeatView.as_view(), name="heartbeat"),
    path("checks/webhook", SessionCheckWebhookView.as_view(), name="checks-webhook"),
    path("checks/session/", ManualSessionCheckView.as_view(), name="checks-session"),
    path("report/incident", ReportIncidentView.as_view(), name="report-incident"),
    path("report/check", ReportCheckView.as_view(), name="report-check"),
    # Per-environment ops status + digests (ADR-028): secret-gated ingest + session-auth reads.
    path("environments/<str:env>/status", EnvStatusIngestView.as_view(), name="env-status-ingest"),
    path("environments/<str:env>/status/latest", EnvStatusReadView.as_view(), name="env-status-latest"),
    path("environments/<str:env>/digest", DigestIngestView.as_view(), name="env-digest-ingest"),
    path("environments/<str:env>/digests", DigestListView.as_view(), name="env-digests"),
    path("webhook-echo", WebhookEchoView.as_view(), name="webhook-echo"),
    path("health", HealthView.as_view(), name="health"),
    path("status", StatusView.as_view(), name="status"),
    path("status/stream", status_stream_view, name="status-stream"),
]
