from rest_framework import serializers

from . import services
from .models import Case, Digest, EnvStatus, Tier, Transition


class DigestIngestSerializer(serializers.Serializer):
    """Ingest body for a per-env health digest (ADR-028). `special` is the 'speci' flag — an ad-hoc
    incident digest vs a routine scheduled one. The status ingest has NO serializer: its body is
    arbitrary JSON stored verbatim."""

    content = serializers.CharField()
    title = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    special = serializers.BooleanField(required=False, default=False)


class EnvStatusReadSerializer(serializers.ModelSerializer):
    class Meta:
        model = EnvStatus
        fields = ["id", "environment", "payload", "created_at"]


class DigestReadSerializer(serializers.ModelSerializer):
    class Meta:
        model = Digest
        fields = ["id", "environment", "title", "content", "special", "created_at"]


class TransitionSerializer(serializers.ModelSerializer):
    # The stored actor is the user's pk (survives renames); the name is resolved for display.
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = Transition
        fields = [
            "id", "from_status", "from_tier", "to_status", "to_tier",
            "actor", "actor_name", "reason", "at",
        ]

    def get_actor_name(self, obj) -> str:
        return services.actor_label(obj.actor)


class CaseSerializer(serializers.ModelSerializer):
    """One case at any stage (ADR-069). Incident fields are empty until the case reaches the incident
    stage; `transitions` is the engine's audit trail."""
    transitions = TransitionSerializer(many=True, read_only=True)
    customer_verification = serializers.SerializerMethodField()
    routes = serializers.SerializerMethodField()
    telemetry_lifts = serializers.SerializerMethodField()

    def get_routes(self, case):
        """The actions the answer routed to (ADR-086). Detail only, like customer_verification."""
        view = self.context.get("view")
        if view is not None and getattr(view, "action", None) == "list":
            return None
        from . import routes
        return [routes.as_json(action) for action in case.routes.all()]

    def get_telemetry_lifts(self, case):
        """Quiet-mode lifts for the case's services (ADR-088). Detail only."""
        view = self.context.get("view")
        if view is not None and getattr(view, "action", None) == "list":
            return None
        from . import quiet
        return [quiet.as_json(row) for row in case.telemetry_lifts.select_related("quiet_flag", "case")]

    def get_customer_verification(self, case):
        """What each customer's feed says about impact and recovery (ADR-079). Detail only: a list
        doesn't pay two queries per case for it."""
        view = self.context.get("view")
        if view is not None and getattr(view, "action", None) == "list":
            return None
        from . import feed
        return feed.verification(case)

    class Meta:
        model = Case
        fields = [
            "id", "number", "stage", "outcome", "title", "source", "signal",
            "customer", "service", "supplier",
            "assessment_status", "verdict", "confidence", "conclusion", "severity", "impact",
            "responsibility", "fault_domain", "answered_at", "answered_by",
            "automation_state", "automation_policy",
            "current_tier", "acknowledged_at", "assignee", "sla_deadline_at", "escalation_execution_arn",
            "needs_review", "signal_at", "promoted_at", "resolved_at", "closed_at",
            "created_at", "updated_at", "transitions", "customer_verification", "routes", "telemetry_lifts",
        ]
        read_only_fields = fields  # state changes go through the action endpoints only


class ReviewSerializer(serializers.Serializer):
    needed = serializers.BooleanField()
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class ActionSerializer(serializers.Serializer):
    """Input for ack/escalate/resolve. `expected_tier` enforces optimistic
    concurrency (ADR-007): the client states which tier it believes it is acting on,
    and the server rejects if the case has since moved."""

    expected_tier = serializers.ChoiceField(choices=Tier.choices, required=False)
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class IntakeSerializer(serializers.Serializer):
    source = serializers.CharField()
    title = serializers.CharField()
    source_event_id = serializers.CharField(required=False, allow_blank=True, default="")
    payload = serializers.JSONField(required=False, default=dict)


class PublicIncidentSerializer(serializers.Serializer):
    """Public, unauthenticated incident report from the status-page form (ADR-027). Tight bounds keep
    the anonymous write surface small; the body is stored as the incident payload, not trusted."""

    title = serializers.CharField(max_length=200, trim_whitespace=True)
    detail = serializers.CharField(max_length=2000, required=False, allow_blank=True, default="")


class PublicCheckSerializer(serializers.Serializer):
    """Public Session Check submission (ADR-027): a visitor reports their own session correlation id.
    The id is a non-secret uuid4 hex (32 chars) surfaced by the app; we validate the shape so the
    anonymous path can only enqueue well-formed checks."""

    session = serializers.RegexField(
        r"^[0-9a-fA-F]{32}$",
        error_messages={"invalid": "Enter the 32-character session id shown in the app."},
    )


class SessionCheckSerializer(serializers.Serializer):
    """Inbound Session Check request (ADR-022). `subject` is the non-secret session correlation id
    (kind=session) or the plaintext user/customer id (kind=user, HMAC'd server-side)."""

    subject_kind = serializers.ChoiceField(choices=[("session", "session"), ("user", "user")])
    subject = serializers.CharField()
    window_from = serializers.DateTimeField(required=False, allow_null=True, default=None)
    window_to = serializers.DateTimeField(required=False, allow_null=True, default=None)
    source = serializers.ChoiceField(
        choices=[("partner", "partner"), ("e2e", "e2e"), ("manual", "manual")],
        required=False,
        default="partner",
    )
