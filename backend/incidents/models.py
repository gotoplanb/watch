"""
Domain model.

One occurrence is one `Case` (ADR-069) whose `stage` moves assessing -> incident -> review ->
closed. While it's an incident, the tier lifecycle is `current_tier` + `acknowledged_at` (ADR-007);
`Status` (OPEN/RESOLVED) survives only as the vocabulary of the engine's `Transition` audit rows.
"""
import secrets
import uuid

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone

# Environment label (ADR-028) — a free but bounded string; prod/nonprod today, a new label just works.
ENV_LABEL = RegexValidator(r"^[a-z0-9-]+$", "environment must be lowercase letters, digits, or hyphens")


class Status(models.TextChoices):
    OPEN = "OPEN", "Open"
    RESOLVED = "RESOLVED", "Resolved"


class Tier(models.TextChoices):
    T1 = "T1", "Tier 1"
    T2 = "T2", "Tier 2"
    T3 = "T3", "Tier 3"


# Ordering used by both escalation (next tier) and authz (tier-or-above, ADR-008).
TIER_ORDER = [Tier.T1, Tier.T2, Tier.T3]


def next_tier(tier: str):
    """The tier above `tier`, or None if already at the top (T3)."""
    idx = TIER_ORDER.index(Tier(tier))
    return TIER_ORDER[idx + 1] if idx + 1 < len(TIER_ORDER) else None


# --- Operating mode + T1 triage taxonomy (ADR-035 / ADR-036) ---

class OperatingMode(models.TextChoices):
    HIGHWAY = "highway", "Highway"  # default posture: healthy until proven otherwise
    RACE = "race", "Race"           # release window: healthy must be proven; declared start + all-clear


class Responsibility(models.TextChoices):
    CLIENT = "client", "Client"      # the customer's side (their config, their usage)
    INTERNAL = "internal", "Internal"  # our code / our infra
    VENDOR = "vendor", "Vendor"      # a third-party dependency we sit on


class FaultDomain(models.TextChoices):
    ENVIRONMENT = "environment", "Environment"
    SOFTWARE = "software", "Software"


class TriageVerdict(models.TextChoices):
    REAL = "real", "Real"
    FALSE_POSITIVE = "false_positive", "False positive"
    UNDETERMINED = "undetermined", "Undetermined"


class TriageDisposition(models.TextChoices):
    AUTO_RESOLVE = "auto_resolve", "Auto-resolve"    # false positive in highway mode (ADR-036)
    AUTO_ESCALATE = "auto_escalate", "Auto-escalate"  # internal fault in race mode (ADR-037)
    NO_ACTION = "no_action", "No action"             # classification is advisory; SLA engine unchanged


class AssessmentStatus(models.TextChoices):
    NEW = "new", "New"
    INVESTIGATING = "investigating", "Investigating"
    MONITORING = "monitoring", "Monitoring"
    NO_ISSUE = "no_issue", "Closed · no issue"
    PROMOTED = "promoted", "Promoted to incident"


class AssessmentVerdict(models.TextChoices):
    UNKNOWN = "unknown", "Inconclusive"
    NO_ISSUE = "no_issue", "No degradation found"
    DEGRADED = "degraded", "Service degradation"


class AssessmentConfidence(models.TextChoices):
    UNKNOWN = "unknown", "Not assessed"
    LOW = "low", "Low"
    MEDIUM = "medium", "Medium"
    HIGH = "high", "High"


class CaseStage(models.TextChoices):
    ASSESSING = "assessing", "Assessing"
    INCIDENT = "incident", "Incident"
    REVIEW = "review", "Review"
    CLOSED = "closed", "Closed"


OPEN_STAGES = (CaseStage.ASSESSING, CaseStage.INCIDENT)


class CaseOutcome(models.TextChoices):
    NONE = "", "—"
    NO_ISSUE = "no_issue", "No issue"
    RESOLVED = "resolved", "Resolved"


class Case(models.Model):
    """One occurrence, from the first signal to the closed review (ADR-069). The stage decides which
    rules apply and who mostly works it. Incident-only fields stay empty until the case reaches the
    incident stage; promotion is a stage change on this row, never a new record."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # CASE-0000-0151, for life. Direct intake inserts with a unique placeholder first (see intake).
    number = models.CharField(max_length=48, unique=True)
    stage = models.CharField(max_length=16, choices=CaseStage.choices, default=CaseStage.ASSESSING)
    outcome = models.CharField(max_length=16, choices=CaseOutcome.choices, blank=True, default="")

    # Intake. Idempotency (ADR-009): source event id, else a content hash; unique among OPEN cases.
    title = models.CharField(max_length=512)
    source = models.CharField(max_length=128)
    signal = models.TextField(blank=True, default="")
    payload = models.JSONField(default=dict)
    dedupe_key = models.CharField(max_length=128)
    # ADR-059: the source's stable id for the condition; a re-fire or a recovery finds the case by it.
    correlation_key = models.CharField(max_length=256, blank=True, db_index=True)
    customer = models.CharField(max_length=128, blank=True)
    service = models.CharField(max_length=128, blank=True)
    supplier = models.CharField(max_length=128, blank=True)
    signal_at = models.DateTimeField(default=timezone.now)

    # Assessing (ADR-054)
    assessment_status = models.CharField(max_length=16, choices=AssessmentStatus.choices,
                                         default=AssessmentStatus.NEW)
    verdict = models.CharField(max_length=16, choices=AssessmentVerdict.choices, default=AssessmentVerdict.UNKNOWN)
    confidence = models.CharField(max_length=16, choices=AssessmentConfidence.choices,
                                  default=AssessmentConfidence.UNKNOWN)
    conclusion = models.TextField(blank=True)
    severity = models.CharField(max_length=2, choices=[(f"P{n}", f"P{n}") for n in range(1, 5)], default="P3")
    impact = models.CharField(max_length=16, choices=[("unknown", "Unknown"), ("none", "None"), ("low", "Low"),
                                                      ("moderate", "Moderate"), ("high", "High")], default="unknown")
    automation_state = models.CharField(max_length=16, default="manual",
                                        choices=[(s, s.capitalize()) for s in ("manual", "queued", "running", "complete", "failed")])
    automation_policy = models.ForeignKey("AssessmentPolicy", null=True, blank=True, on_delete=models.PROTECT)
    recurrence_key = models.CharField(max_length=128, blank=True)
    # ADR-061: when a "monitoring" case next reruns its policy's checks (null: not scheduled).
    next_recheck_at = models.DateTimeField(null=True, blank=True)
    # #77: the assessment SLA. When it passes while the case is still assessing, T2 is paged once.
    assessment_due_at = models.DateTimeField(null=True, blank=True)
    assessment_escalated_at = models.DateTimeField(null=True, blank=True)

    assignee = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                 on_delete=models.SET_NULL, related_name="cases")

    # Incident (ADR-007): the tier lifecycle and the escalation engine's handles. Exactly one
    # outstanding task token per case — the current tier's waitForTaskToken — so one field suffices.
    promoted_at = models.DateTimeField(null=True, blank=True)  # the incident clock starts here
    current_tier = models.CharField(max_length=8, choices=Tier.choices, default=Tier.T1)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    sla_deadline_at = models.DateTimeField(null=True, blank=True)
    escalation_execution_arn = models.CharField(max_length=256, blank=True, default="")
    current_task_token = models.TextField(blank=True, default="")
    engine_start_failures = models.PositiveIntegerField(default=0)
    engine_start_retry_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    # Latest T1 triage classification (ADR-036), denormalized for display; TriageDecision is the audit.
    triage_responsibility = models.CharField(max_length=16, choices=Responsibility.choices, blank=True, default="")
    triage_fault_domain = models.CharField(max_length=16, choices=FaultDomain.choices, blank=True, default="")
    triage_verdict = models.CharField(max_length=16, choices=TriageVerdict.choices, blank=True, default="")
    # The answer (ADR-085): whose problem, and what kind, beside `impact`. Triage or a person sets them;
    # `answered_at` is the first moment all three were known (or impact was "none") and never moves.
    responsibility = models.CharField(max_length=16, choices=Responsibility.choices, blank=True, default="")
    fault_domain = models.CharField(max_length=16, choices=FaultDomain.choices, blank=True, default="")
    answered_at = models.DateTimeField(null=True, blank=True)
    answered_by = models.CharField(max_length=128, blank=True, default="")

    # Review (ADR-069 §4): chosen, not automatic. Escalation to T3 marks it; only T3 clears that mark.
    needs_review = models.BooleanField(default=False)
    # ADR-051: the T1 assistant's cadence. A nudge is due at next_nudge_at; nudges nobody answered
    # (no human activity since) count up, and N of them escalate. Update drafts have their own clock.
    next_nudge_at = models.DateTimeField(null=True, blank=True)
    last_nudge_at = models.DateTimeField(null=True, blank=True)
    unanswered_nudges = models.PositiveSmallIntegerField(default=0)
    next_update_draft_at = models.DateTimeField(null=True, blank=True)
    review_marked_by_t3_escalation = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            # ADR-009 / ADR-069 §7: dedupe is scoped to OPEN cases. A retry while open collides and
            # no-ops; the same delivery after the case closed opens a new case.
            models.UniqueConstraint(
                fields=["dedupe_key"],
                condition=models.Q(stage__in=["assessing", "incident"]),
                name="uniq_open_case_dedupe_key",
            ),
        ]
        indexes = [
            models.Index(fields=["stage", "current_tier"], name="case_stage_tier_idx"),
            models.Index(fields=["assessment_status", "-created_at"], name="case_queue_idx"),
        ]

    @property
    def is_incident(self) -> bool:
        return self.stage == CaseStage.INCIDENT

    @property
    def was_incident(self) -> bool:
        return self.promoted_at is not None

    @property
    def engine_status(self) -> str:
        """OPEN while the case is an incident, RESOLVED once it has been resolved: the vocabulary
        of the engine's Transition rows (ADR-007)."""
        return Status.RESOLVED if self.resolved_at else Status.OPEN

    def save(self, *args, **kwargs):
        if not self.number:
            from . import numbering
            self.number = numbering.next_number("CASE")
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.number} [{self.stage}/{self.current_tier}] {self.title}"


class Transition(models.Model):
    """
    Append-only audit record (spec §3). Manual and automatic escalations write the
    SAME shape — the trail is agnostic to *how* a transition happened.
    `actor` is a user id (str) or the sentinel `system:auto-escalation`.
    """

    SYSTEM_ACTOR = "system:auto-escalation"

    id = models.BigAutoField(primary_key=True)
    case = models.ForeignKey("Case", related_name="transitions", on_delete=models.CASCADE)

    from_status = models.CharField(max_length=16, choices=Status.choices)
    from_tier = models.CharField(max_length=8, choices=Tier.choices)
    to_status = models.CharField(max_length=16, choices=Status.choices)
    to_tier = models.CharField(max_length=8, choices=Tier.choices)

    actor = models.CharField(max_length=128)
    reason = models.CharField(max_length=512, blank=True, default="")
    at = models.DateTimeField(auto_now_add=True)

    # Annotations (ADR-021) can target a Transition too — mark up an authoritative state change
    # for RCA without mutating it. GenericRelation is read-only sugar over the Annotation GFK.
    annotations = GenericRelation("Annotation", related_query_name="transition")

    class Meta:
        ordering = ["at", "id"]

    def __str__(self):
        return f"{self.case_id}: {self.from_tier}->{self.to_tier} by {self.actor}"


class EventType(models.TextChoices):
    NOTE = "note", "Note"        # human message (actor = username)
    SYSTEM = "system", "System"  # escalation-engine narrative
    AI = "ai", "AI triage"       # AI-assisted triage finding (§8, #17)


class TimelineEvent(models.Model):
    """A timeline entry on a Problem (ADR-031). Cases keep their own append-only `CaseEvent`
    history (ADR-069); this generic form remains for problems. Annotatable like any event."""

    id = models.BigAutoField(primary_key=True)
    # Target record (ADR-031) — object_id is a CharField because records use UUID primary keys.
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.CharField(max_length=64)
    record = GenericForeignKey("content_type", "object_id")
    type = models.CharField(max_length=8, choices=EventType.choices, default=EventType.NOTE)
    actor = models.CharField(max_length=128, blank=True, default="")  # username / system:… / argus
    body = models.TextField(blank=True, default="")
    data = models.JSONField(default=dict, blank=True)
    occurred_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    annotations = GenericRelation("Annotation", related_query_name="timeline_event")

    class Meta:
        ordering = ["occurred_at", "id"]
        indexes = [models.Index(fields=["content_type", "object_id"], name="tlevent_record_idx")]

    def __str__(self):
        return f"{self.content_type_id}:{self.object_id} — {self.type} by {self.actor or 'system'}"


class AnnotationTag(models.TextChoices):
    NOTE = "note", "Note"
    UNEXPECTED = "unexpected", "Unexpected"
    ROOT_CAUSE = "root-cause", "Root cause"
    CONTRIBUTING = "contributing", "Contributing"


class Annotation(models.Model):
    """A human note/tag attached to ANY timeline event — a Transition or a TimelineEvent (ADR-021).
    Orthogonal to the event's own authorship: an authoritative Transition can be marked up for RCA
    ("this shouldn't have happened" / "root cause here") without touching the escalation write-path.
    Targets its event via a GenericForeignKey."""

    id = models.BigAutoField(primary_key=True)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveBigIntegerField()
    target = GenericForeignKey("content_type", "object_id")

    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    body = models.TextField(blank=True, default="")
    tag = models.CharField(max_length=16, choices=AnnotationTag.choices, default=AnnotationTag.NOTE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["content_type", "object_id"])]

    def __str__(self):
        return f"annotation[{self.tag}] by {self.author.username if self.author else 'unknown'}"


class OnCallShift(models.Model):
    """On-call schedule (ADR-012). Defines *responsibility* — who is on-call for a tier
    during a window — distinct from Group membership (which defines *capability*/authz).
    `services.current_on_call(tier)` resolves the active shift; the engine auto-assigns
    the incident to it on tier entry. A gap leaves the incident unassigned (still
    actionable by any tier-or-above member)."""

    id = models.BigAutoField(primary_key=True)
    tier = models.CharField(max_length=8, choices=Tier.choices)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="on_call_shifts", on_delete=models.CASCADE
    )
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    # ADR-066 §7: "irm" rows are a read-only copy of a Grafana IRM schedule; `external_id` is
    # IRM's shift (rotation) pk. "watch" rows are entered here (local, or no IRM).
    source = models.CharField(max_length=16, default="watch")
    external_id = models.CharField(max_length=64, blank=True)

    class Meta:
        ordering = ["-starts_at", "-id"]
        indexes = [models.Index(fields=["tier", "starts_at", "ends_at"])]

    def __str__(self):
        return f"{self.tier} {self.user}: {self.starts_at:%b %d %H:%M}–{self.ends_at:%b %d %H:%M}"


class CheckSubjectKind(models.TextChoices):
    SESSION = "session", "Session"  # subject_hash = the non-secret session correlation id
    USER = "user", "User"           # subject_hash = HMAC(SESSION_USER_HMAC_KEY, user/customer id)


class CheckStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    DONE = "done", "Done"
    INDETERMINATE = "indeterminate", "Indeterminate"


class CheckSource(models.TextChoices):
    PARTNER = "partner", "Partner"
    E2E = "e2e", "E2E"
    MANUAL = "manual", "Manual"
    SELF_REPORT = "self_report", "Self-report"  # public status-page form (ADR-027)


class SessionCheck(models.Model):
    """On-demand error-span lookup for a session or user (ADR-022) — the inverse of an incident
    ("go look for problems", not "a human declared one"). Stores only hashes; no plaintext PII."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    subject_kind = models.CharField(max_length=8, choices=CheckSubjectKind.choices)
    subject_hash = models.CharField(max_length=128)  # session correlation id, or HMAC of a user id
    window_from = models.DateTimeField(null=True, blank=True)
    window_to = models.DateTimeField(null=True, blank=True)
    source = models.CharField(max_length=16, choices=CheckSource.choices, default=CheckSource.MANUAL)
    status = models.CharField(max_length=16, choices=CheckStatus.choices, default=CheckStatus.QUEUED)
    verdict = models.CharField(max_length=128, blank=True, default="")  # clean | errors_found:N | aged_out
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["subject_kind", "subject_hash"])]

    def __str__(self):
        return f"check {self.subject_kind}:{self.subject_hash[:12]} [{self.status}]"


class ErrorSpan(models.Model):
    """An error span a SessionCheck found in the trace backend (ADR-022)."""

    id = models.BigAutoField(primary_key=True)
    session_check = models.ForeignKey(SessionCheck, related_name="error_spans", on_delete=models.CASCADE)
    trace_id = models.CharField(max_length=64)
    span_id = models.CharField(max_length=32, blank=True, default="")
    name = models.CharField(max_length=256, blank=True, default="")
    service = models.CharField(max_length=128, blank=True, default="")
    status = models.CharField(max_length=32, blank=True, default="")
    http_status = models.IntegerField(null=True, blank=True)
    # OTel span kind ("server" | "client" | …): `client` marks an outbound call, which the
    # routing matrix reads as third-party origin (ADR-037).
    kind = models.CharField(max_length=16, blank=True, default="")
    ts = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["ts", "id"]

    def __str__(self):
        return f"error span {self.name or self.span_id} ({self.trace_id[:12]})"


class OperatingModeWindow(models.Model):
    """A declared operating-mode window (ADR-035). Highway is the ambient state and needs no row;
    race is the exception that must be declared — with an actor, a reason, and an all-clear.
    Append-only: closing a window sets `ended_at`, never deletes."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    mode = models.CharField(max_length=8, choices=OperatingMode.choices, default=OperatingMode.RACE)
    actor = models.CharField(max_length=128)
    reason = models.CharField(max_length=512, blank=True, default="")
    started_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True)  # null = window still open
    # ADR-053: the all-clear is declared too, and a long race is re-confirmed, never auto-closed.
    closed_by = models.CharField(max_length=128, blank=True, default="")
    close_reason = models.CharField(max_length=512, blank=True, default="")
    confirmed_at = models.DateTimeField(null=True, blank=True)  # last "still racing" answer

    class Meta:
        ordering = ["-started_at", "-id"]

    def __str__(self):
        state = "open" if self.ended_at is None else "closed"
        return f"{self.mode} window ({state}) by {self.actor}"


class TriageDecision(models.Model):
    """Append-only T1 triage record (ADR-036) — one row per classification, human or assistant.
    The substrate for the escalation-correctness audit: every automated decision, including
    'did nothing', is a gradeable row. The AI only ever fills the classification; the disposition
    is computed by the pure `triage.dispose()` — AI classifies, code disposes."""

    ASSISTANT_ACTOR = "system:t1-assistant"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey("Case", related_name="triage_decisions", on_delete=models.CASCADE)
    actor = models.CharField(max_length=128)  # a user id (str) or ASSISTANT_ACTOR
    responsibility = models.CharField(max_length=16, choices=Responsibility.choices)
    fault_domain = models.CharField(max_length=16, choices=FaultDomain.choices)
    verdict = models.CharField(max_length=16, choices=TriageVerdict.choices)
    confidence = models.FloatField(null=True, blank=True)  # 0..1; null for human decisions
    rationale = models.TextField(blank=True, default="")
    evidence = models.JSONField(default=dict)  # snapshot of what was consulted (check, spans)
    disposition = models.CharField(
        max_length=16, choices=TriageDisposition.choices, default=TriageDisposition.NO_ACTION
    )
    mode = models.CharField(max_length=8, choices=OperatingMode.choices, default=OperatingMode.HIGHWAY)
    provider = models.CharField(max_length=16, blank=True, default="")  # stub | bedrock | conduct
    model = models.CharField(max_length=128, blank=True, default="")   # the model that actually ran
    # sha256 of the triage prompt an AI decision ran under: with provider and model, the fingerprint
    # its grades count toward (ADR-076 §3). Blank for matrix decisions.
    prompt_sha256 = models.CharField(max_length=64, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"triage {self.verdict} ({self.responsibility}/{self.fault_domain}) by {self.actor}"


class AutonomyOverride(models.Model):
    """ADR-076 §5: the triage assistant lost its action in one matrix entry (verdict × cell × mode).
    While active, an AI decision there is disposed as no_action whatever the matrix says. Written
    automatically on a costly miss or a slip below the bar; never deleted. A T3 clears it once, with a
    reason; the matrix PR that makes it permanent is a person's call."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    verdict = models.CharField(max_length=16, choices=TriageVerdict.choices)
    cell = models.CharField(max_length=40)  # the matrix entry's key: "internal/software" or "*"
    mode = models.CharField(max_length=8, choices=OperatingMode.choices)
    matrix_action = models.CharField(max_length=16)  # what the matrix said when it was narrowed
    reason = models.TextField()
    case = models.ForeignKey("Case", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    grade = models.ForeignKey("EscalationGrade", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    cleared_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    clear_reason = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"autonomy override {self.verdict} {self.cell} {self.mode}"


class OAuthClient(models.Model):
    """A registered OAuth client (ADR-038) — e.g. the claude.ai custom connector. Manually
    created (management command / admin), conduct-style: no dynamic registration. Deactivating
    a client is the kill switch for every token it ever issued."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client_id = models.CharField(max_length=64, unique=True)
    client_secret_hash = models.CharField(max_length=64)  # sha256; raw exists only at creation
    name = models.CharField(max_length=128)
    redirect_uris = models.JSONField(default=list)  # exact-match allowlist
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"oauth client {self.name} ({self.client_id[:12]}…)"


class OAuthAuthorizationCode(models.Model):
    """A single-use authorization code (ADR-038), bound to the USER who approved consent —
    watch's principal is the human (tier authz, attribution), not the client app."""

    id = models.BigAutoField(primary_key=True)
    code_hash = models.CharField(max_length=64, unique=True)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE, related_name="codes")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    redirect_uri = models.CharField(max_length=512)
    code_challenge = models.CharField(max_length=128)  # PKCE S256 only
    code_challenge_method = models.CharField(max_length=8, default="S256")
    scope = models.CharField(max_length=64, default="mcp")
    used = models.BooleanField(default=False)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)


class OAuthToken(models.Model):
    """An access/refresh token pair (ADR-038). Hashes only — raw values exist in transit once.
    Refresh rotates: the old pair is revoked when redeemed."""

    id = models.BigAutoField(primary_key=True)
    access_token_hash = models.CharField(max_length=64, unique=True)
    refresh_token_hash = models.CharField(max_length=64, unique=True)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE, related_name="tokens")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    scope = models.CharField(max_length=64, default="mcp")
    access_expires_at = models.DateTimeField()
    refresh_expires_at = models.DateTimeField()
    revoked = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)


class WebhookSubscription(models.Model):
    """A registered receiver of Watch's outbound events (ADR-023). `event_types` empty = all."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    url = models.URLField(max_length=512)
    secret = models.CharField(max_length=128)  # per-receiver HMAC signing key
    event_types = models.JSONField(default=list, blank=True)  # [] = all events
    # ADR-073: case-field filters, e.g. {"source": ["sumo"], "severity": ["P1", "P2"]}; {} = every case.
    filters = models.JSONField(default=dict, blank=True)
    active = models.BooleanField(default=True)
    description = models.CharField(max_length=256, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def matches(self, event_type: str, case: dict | None = None) -> bool:
        """The event type is wanted, and the case (its snapshot) passes every filter. An event with no
        case (mode.*) only reaches hooks without case filters."""
        if self.event_types and event_type not in self.event_types:
            return False
        if not self.filters:
            return True
        return case is not None and all(str(case.get(field, "")) in values for field, values in self.filters.items())

    def __str__(self):
        return f"webhook -> {self.url}"


class DeliveryStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    DELIVERED = "delivered", "Delivered"
    FAILED = "failed", "Failed"


class WebhookDelivery(models.Model):
    """One delivery attempt of an event to a subscription (ADR-023) — the outbound audit trail,
    mirror of the inbound intake record."""

    id = models.BigAutoField(primary_key=True)
    subscription = models.ForeignKey(
        WebhookSubscription, related_name="deliveries", on_delete=models.CASCADE
    )
    event_type = models.CharField(max_length=64)
    event_id = models.UUIDField()
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=16, choices=DeliveryStatus.choices, default=DeliveryStatus.PENDING)
    status_code = models.IntegerField(null=True, blank=True)
    attempts = models.IntegerField(default=0)
    error = models.CharField(max_length=512, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["event_type"]), models.Index(fields=["status"])]

    def __str__(self):
        return f"delivery {self.event_type} -> {self.subscription_id} [{self.status}]"


class PageStatus(models.TextChoices):
    SENT = "sent", "Sent"
    FAILED = "failed", "Failed"


class Page(models.Model):
    """Audit of an escalation page attempt (ADR-013) — one row per attempt, best-effort. Records the
    resolved on-call target (or the tier-topic fallback on a rota gap) and whether ntfy accepted it."""

    id = models.BigAutoField(primary_key=True)
    case = models.ForeignKey("Case", related_name="pages", on_delete=models.CASCADE)
    tier = models.CharField(max_length=2, choices=Tier.choices)
    topic = models.CharField(max_length=200)
    target = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    status = models.CharField(max_length=8, choices=PageStatus.choices)
    error = models.CharField(max_length=320, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["case", "-created_at"])]

    def __str__(self):
        return f"page {self.topic} [{self.status}]"


class EnvStatus(models.Model):
    """Per-environment ops status (ADR-028). `payload` is stored VERBATIM — no schema; the posted JSON
    itself defines the groupings the display renders. History kept; the newest row per env is 'current'.
    Watch is a dumb store here — it never reasons about the payload shape."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    environment = models.CharField(max_length=64, validators=[ENV_LABEL])
    payload = models.JSONField()
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["environment", "-created_at"])]

    def __str__(self):
        return f"status {self.environment} @ {self.created_at:%Y-%m-%d %H:%M}"


class Digest(models.Model):
    """Per-environment health digest (ADR-028) — markdown, pasted into Slack. `special` (the 'speci'
    flag) marks an ad-hoc digest published during an incident vs the routine scheduled ones."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    environment = models.CharField(max_length=64, validators=[ENV_LABEL])
    content = models.TextField()
    title = models.CharField(max_length=200, blank=True, default="")
    special = models.BooleanField(default=False)
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["environment", "-created_at"])]

    def __str__(self):
        flag = " [special]" if self.special else ""
        return f"digest {self.environment}{flag} @ {self.created_at:%Y-%m-%d %H:%M}"


def _gen_seed() -> str:
    return secrets.token_hex(16)


class UserKeyring(models.Model):
    """Per-user rotation seed (ADR-030). A single random `secret` mixed into every per-user derived
    credential (ops API key, ntfy paging topic, …). Rotating it rolls all of a user's links at once —
    per-user revocation without a key-per-credential table. Created at user creation (signal)."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="keyring")
    secret = models.CharField(max_length=64, default=_gen_seed)
    rotated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def rotate(self):
        self.secret = _gen_seed()
        self.rotated_at = timezone.now()
        self.save(update_fields=["secret", "rotated_at"])

    def __str__(self):
        return f"keyring[{self.user_id}]"


class UserSession(models.Model):
    """Reverse index of a user's active login sessions (ADR-008). Sessions live only in Valkey (cache
    backend), which has no user→sessions lookup — so we record each authenticated session key here to
    enable 'sign out everywhere' + admin force sign-out. One row per login; rows are pruned on flush
    (a leftover row for an already-expired session is harmless — deleting it is a no-op)."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="session_index")
    session_key = models.CharField(max_length=40, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["user", "-created_at"])]

    def __str__(self):
        return f"session[{self.user_id}] {self.session_key[:8]}…"


class RecordCounter(models.Model):
    """Per-prefix monotonic counter for human record numbers (ADR-031, ADR-069): CASE-/PRB-. Incremented
    under `select_for_update` (a no-op on sqlite, which serializes writes anyway) so numbers are
    unique; gaps are fine (ServiceNow-style)."""

    prefix = models.CharField(max_length=8, primary_key=True)
    value = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"{self.prefix}={self.value}"


class ProblemStatus(models.TextChoices):
    OPEN = "open", "Open"
    INVESTIGATING = "investigating", "Investigating"
    KNOWN_ERROR = "known_error", "Known error"
    RESOLVED = "resolved", "Resolved"
    CLOSED = "closed", "Closed"


class Problem(models.Model):
    """A thin ops record (ADR-031) — the root-cause ticket behind recurring incidents. No escalation
    engine (that's incident-only); it shares the generic timeline + links. `data` holds variable bits."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    number = models.CharField(max_length=20, unique=True, null=True, blank=True)  # PRB-0000-0007
    title = models.CharField(max_length=512)
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=16, choices=ProblemStatus.choices, default=ProblemStatus.OPEN)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Shared timeline (ADR-031) — work notes / system / AI events attach here via the GFK.
    events = GenericRelation("TimelineEvent")

    class Meta:
        ordering = ["-created_at", "-id"]

    def save(self, *args, **kwargs):
        if not self.number:
            from . import numbering
            self.number = numbering.next_number("PRB")
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.number or self.id} [{self.status}] {self.title}"


class LinkKind(models.TextChoices):
    RELATES_TO = "relates_to", "relates to"
    CAUSED_BY = "caused_by", "caused by"
    DUPLICATE_OF = "duplicate_of", "duplicate of"
    BLOCKS = "blocks", "blocks"
    # ADR-036: incident `created_from` check — the check *found* the problem, it didn't cause it.
    CREATED_FROM = "created_from", "created from"


class RecordLink(models.Model):
    """One generic, directed link between any two records (ADR-031) — Jira-style issue-links. Both ends
    are GenericForeignKeys, so incident/problem/rca/check link freely without per-pair join tables. The
    kind carries the meaning (`from` kind `to`); display shows direction (→ outgoing, ← incoming)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    from_content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    from_object_id = models.CharField(max_length=64)
    from_record = GenericForeignKey("from_content_type", "from_object_id")
    to_content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    to_object_id = models.CharField(max_length=64)
    to_record = GenericForeignKey("to_content_type", "to_object_id")
    kind = models.CharField(max_length=16, choices=LinkKind.choices, default=LinkKind.RELATES_TO)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["from_content_type", "from_object_id"], name="reclink_from_idx"),
            models.Index(fields=["to_content_type", "to_object_id"], name="reclink_to_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["from_content_type", "from_object_id", "to_content_type", "to_object_id", "kind"],
                name="uniq_record_link",
            )
        ]

    def __str__(self):
        return f"{self.from_content_type_id}:{self.from_object_id} -{self.kind}-> {self.to_content_type_id}:{self.to_object_id}"


class CaseEventQuerySet(models.QuerySet):
    def bulk_create(self, objs, **kwargs):
        if kwargs.get("update_conflicts"):
            raise ValueError("Append-only records cannot be upserted")
        return super().bulk_create(objs, **kwargs)

    def update(self, **kwargs):
        raise ValueError("Case history is append-only; append a correction instead")

    def delete(self):
        raise ValueError("Case history is append-only")


class CaseEvent(models.Model):
    """The case's one append-only history across every stage (ADR-069). Engine `Transition` rows
    render inline beside it."""
    id = models.BigAutoField(primary_key=True)
    case = models.ForeignKey(Case, on_delete=models.PROTECT, related_name="history")
    kind = models.CharField(max_length=64)
    actor = models.CharField(max_length=128)
    body = models.TextField()
    data = models.JSONField(default=dict)
    occurred_at = models.DateTimeField(default=timezone.now)
    recorded_at = models.DateTimeField(auto_now_add=True)
    annotations = GenericRelation("Annotation", related_query_name="case_event")
    objects = CaseEventQuerySet.as_manager()

    class Meta:
        ordering = ["occurred_at", "id"]

    @property
    def type(self):
        if self.kind == "comment":
            return EventType.NOTE
        if self.kind in ("ai_event", "handoff_ready", "handoff_failed"):
            return EventType.AI
        return EventType.SYSTEM

    def __str__(self):
        return f"Event {self.pk} · {self.label} · {self.body[:75]}"

    @property
    def label(self):
        return self.kind.replace("_", " ").capitalize()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("Case history is append-only; append a correction instead")
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Case history is append-only")


class ServiceDependency(models.Model):
    customer = models.CharField(max_length=128)
    service = models.CharField(max_length=128)
    supplier = models.CharField(max_length=128)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["customer", "service", "supplier"], name="unique_service_dependency")]

    def __str__(self):
        return f"{self.supplier} → {self.service} → {self.customer}"


class DiagnosticRule(models.Model):
    name = models.CharField(max_length=160)
    provider = models.CharField(max_length=16, choices=[("prometheus", "Watchtower / Prometheus"), ("sumo", "Sumo Logic"), ("http", "HTTP check (one-off requests)"), ("fixture", "Local example")])
    query = models.TextField()
    baseline_query = models.TextField(blank=True)
    sample_query = models.TextField(blank=True)
    minimum_samples = models.PositiveIntegerField(default=1)
    comparator = models.CharField(max_length=16, choices=[("above", "Above"), ("below", "Below"), ("deviation", "Absolute % deviation from baseline")])
    threshold = models.FloatField()
    lookback_minutes = models.PositiveIntegerField(default=15)
    fixture_result = models.JSONField(default=dict, blank=True)

    def __str__(self):
        return self.name


class AssessmentPolicy(models.Model):
    name = models.CharField(max_length=160)
    customer = models.CharField(max_length=128, blank=True)
    service = models.CharField(max_length=128, blank=True)
    supplier = models.CharField(max_length=128, blank=True)
    active = models.BooleanField(default=False)
    rules = models.ManyToManyField(DiagnosticRule, blank=True)
    recipients = models.JSONField(default=list)
    auto_promote = models.BooleanField(default=False)
    auto_close_no_issue = models.BooleanField(default=False)
    auto_send = models.BooleanField(default=False)
    # Optional overrides of the timer catalog for this policy's scope (#77); blank = the catalog.
    communication_sla_seconds = models.PositiveIntegerField(null=True, blank=True)
    review_seconds = models.PositiveIntegerField(null=True, blank=True)
    severity = models.CharField(max_length=2, default="P2")
    impact = models.CharField(max_length=16, default="moderate")
    route_to_t2 = models.BooleanField(default=False)
    # ADR-061: how often a "monitoring" assessment reruns this policy's checks; 0 turns it off.
    recheck_minutes = models.PositiveIntegerField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class DiagnosticRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(Case, related_name="diagnostic_runs", on_delete=models.PROTECT)
    rule = models.ForeignKey(DiagnosticRule, on_delete=models.PROTECT)
    state = models.CharField(max_length=16, default="queued")
    result = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)


class Communication(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(Case, related_name="communications", on_delete=models.PROTECT)
    purpose = models.CharField(max_length=64, default="update", choices=[("update", "Status update"), ("initial", "Initial response")])
    state = models.CharField(max_length=16, default="review", choices=[(s, s.capitalize()) for s in ("review", "sent", "suppressed", "expired")])
    revision = models.PositiveIntegerField(default=1)
    auto_send = models.BooleanField(default=False)
    review_deadline = models.DateTimeField()
    sla_deadline = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    sent_by = models.CharField(max_length=128, blank=True)
    suppression_reason = models.TextField(blank=True)
    is_automatic = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["state", "review_deadline"], name="communication_due_idx")]

    @property
    def current(self):
        return self.revisions.get(version=self.revision)

    @property
    def sla_met(self):
        return self.sent_at <= self.sla_deadline if self.sent_at else None


class CommunicationRevision(models.Model):
    communication = models.ForeignKey(Communication, related_name="revisions", on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    subject = models.CharField(max_length=512)
    body = models.TextField()
    recipients = models.JSONField()
    actor = models.CharField(max_length=128)
    auto_send_approved = models.BooleanField(default=False)
    # A request to the feeds it reaches (ADR-079): ask the customer to verify impact or recovery.
    verify = models.CharField(max_length=16, blank=True, default="",
                              choices=[("", "No request"), ("impact", "Verify impact"), ("recovery", "Verify recovery")])
    created_at = models.DateTimeField(auto_now_add=True)
    objects = CaseEventQuerySet.as_manager()

    class Meta:
        ordering = ["version"]
        constraints = [models.UniqueConstraint(fields=["communication", "version"], name="unique_communication_revision")]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("Communication revisions are append-only")
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Communication revisions are append-only")


class OutboxMessage(models.Model):
    """One durable delivery receipt per communication (ADR-051 §5): the audit row for every send,
    whichever transport carried it (`local` = the outbox only; `django` = Django's email backend)."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    communication = models.OneToOneField(Communication, related_name="receipt", on_delete=models.PROTECT)
    revision = models.ForeignKey(CommunicationRevision, on_delete=models.PROTECT)
    delivered_at = models.DateTimeField(default=timezone.now)
    transport = models.CharField(max_length=16, default="local")


class FeedSubscriber(models.Model):
    """A customer organisation that follows the updates Watch sends it (ADR-078). Its own principal:
    not a user, no tier, no case tools. `customers` are the Case.customer values it may see; a
    communication reaches it only when addressed `feed:<slug>`. `secret` is the rotation seed of its
    derived `wf_` key (ADR-030's pattern)."""
    name = models.CharField(max_length=128)
    slug = models.SlugField(max_length=64, unique=True)
    customers = models.JSONField(default=list)
    active = models.BooleanField(default=True)
    secret = models.CharField(max_length=64, default=_gen_seed)
    rotated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def rotate(self):
        self.secret = _gen_seed()
        self.rotated_at = timezone.now()
        self.save(update_fields=["secret", "rotated_at"])

    def covers(self, customer: str) -> bool:
        return bool(customer) and customer in self.customers

    def __str__(self):
        return f"feed:{self.slug}"


class FeedDelivery(models.Model):
    """One sent communication on one feed (ADR-078): the entry the subscriber reads, the replay log
    (its id is the cursor) and the audit of what each customer was told."""
    subscriber = models.ForeignKey(FeedSubscriber, related_name="deliveries", on_delete=models.PROTECT)
    communication = models.ForeignKey(Communication, related_name="feed_deliveries", on_delete=models.PROTECT)
    revision = models.ForeignKey(CommunicationRevision, on_delete=models.PROTECT)
    kind = models.CharField(max_length=16, choices=[(k, k.capitalize()) for k in ("initial", "update", "resolved")])
    delivered_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["id"]
        constraints = [models.UniqueConstraint(fields=["subscriber", "communication"], name="unique_feed_delivery")]


class FeedReply(models.Model):
    """What a feed subscriber tells us (ADR-079): an answer to a verification request, or a message on
    a case sent to its feed. Customer-reported evidence: untrusted text, shown as data, never obeyed."""
    ANSWER, MESSAGE = "answer", "message"
    VERDICTS = {"impact": ("affected", "not_affected"), "recovery": ("recovered", "still_affected")}

    subscriber = models.ForeignKey(FeedSubscriber, related_name="replies", on_delete=models.PROTECT)
    case = models.ForeignKey(Case, related_name="feed_replies", on_delete=models.PROTECT)
    request = models.ForeignKey(Communication, null=True, blank=True, related_name="feed_replies",
                                on_delete=models.PROTECT)
    kind = models.CharField(max_length=8, choices=[(ANSWER, "Answer"), (MESSAGE, "Message")])
    verify = models.CharField(max_length=16, blank=True, default="")
    verdict = models.CharField(max_length=16, blank=True, default="")
    body = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    # The assistant's drafted answer to a message (ADR-079 §3), waiting in the review window.
    reply_draft = models.ForeignKey(Communication, null=True, blank=True, related_name="answers_reply",
                                    on_delete=models.SET_NULL)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["subscriber", "created_at"], name="feedreply_rate_idx")]


class FeedWebhook(models.Model):
    """A feed subscriber's webhook subscription (SEP-3415 webhook delivery, ADR-083): Watch POSTs its
    `status.update` events to `url`, signed with the client's `secret`. Keyed by (subscriber, url, name,
    arguments); `sub_id` is derived from that key and travels in X-MCP-Subscription-Id. Expires unless
    refreshed (`expires_at`); `active` is false while delivery is suspended after repeated failures."""
    subscriber = models.ForeignKey(FeedSubscriber, related_name="webhooks", on_delete=models.CASCADE)
    url = models.URLField(max_length=2000)
    name = models.CharField(max_length=128)
    arguments = models.JSONField(default=dict, blank=True)
    key_hash = models.CharField(max_length=64, unique=True)
    sub_id = models.CharField(max_length=32, unique=True)
    secret = models.CharField(max_length=200)
    previous_secret = models.CharField(max_length=200, blank=True, default="")
    rotated_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    active = models.BooleanField(default=True)
    cursor = models.BigIntegerField(default=0)  # the watermark: every delivery at or before it is done
    last_delivery_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=32, blank=True, default="")
    failed_since = models.DateTimeField(null=True, blank=True)
    consecutive_failures = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)


class FeedWebhookVerification(models.Model):
    """A receiver proved it wants deliveries (the challenge handshake), per (subscriber, url) (ADR-083)."""
    subscriber = models.ForeignKey(FeedSubscriber, related_name="verified_webhooks", on_delete=models.CASCADE)
    url = models.URLField(max_length=2000)
    verified_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["subscriber", "url"], name="unique_webhook_verification")]


class FeedWebhookDelivery(models.Model):
    """One event queued for one webhook (ADR-083). `message_id` is the webhook-id header, reused on retries."""
    PENDING, DELIVERED, ABANDONED = "pending", "delivered", "abandoned"
    webhook = models.ForeignKey(FeedWebhook, related_name="deliveries", on_delete=models.CASCADE)
    delivery = models.ForeignKey(FeedDelivery, on_delete=models.CASCADE)
    message_id = models.CharField(max_length=64, unique=True)
    state = models.CharField(max_length=10, default=PENDING,
                             choices=[(s, s.capitalize()) for s in (PENDING, DELIVERED, ABANDONED)])
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    first_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=32, blank=True, default="")

    class Meta:
        ordering = ["delivery_id"]
        constraints = [models.UniqueConstraint(fields=["webhook", "delivery"], name="unique_webhook_delivery")]
        indexes = [models.Index(fields=["state", "next_attempt_at"], name="webhook_due_idx")]


class SupplierFeed(models.Model):
    """A supplier that publishes MCP Events (SEP-3415): Watch polls it and turns each event into a supplier
    signal, fanned out to the customers that depend on it (F-085 flow 2, ADR-082). Configured by an admin.
    The bearer token is never stored: `token_env` names the environment variable that holds it."""
    name = models.SlugField(max_length=64, unique=True)
    supplier = models.CharField(max_length=128, help_text="The Case.supplier value; ServiceDependency fans it out.")
    url = models.URLField(max_length=500, help_text="The supplier's MCP endpoint (https).")
    event = models.CharField(max_length=128, help_text="The event type to follow, as its events/list names it.")
    arguments = models.JSONField(default=dict, blank=True)
    token_env = models.CharField(max_length=128, blank=True, help_text="Environment variable with the bearer token.")
    title_field = models.CharField(max_length=64, default="title", blank=True)
    correlation_field = models.CharField(max_length=64, blank=True,
                                         help_text="Payload field with the condition's stable id (ADR-059).")
    state_field = models.CharField(max_length=64, default="state", blank=True,
                                   help_text="Payload field whose resolved/recovered/ok value means recovery.")
    active = models.BooleanField(default=True)
    cursor = models.TextField(blank=True, default="")
    next_poll_at = models.DateTimeField(null=True, blank=True)
    last_polled_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.supplier}: {self.event})"


class TierDigest(models.Model):
    """The T2 hourly digest (ADR-051 §6): open T2 incidents, what moved, what stalled. Kept so the
    incident list, the API and MCP can show the latest; emailed to the T2 on call when they have an
    address."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tier = models.CharField(max_length=2, default="T2")
    created_at = models.DateTimeField(default=timezone.now)
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    body = models.TextField()
    # One entry per open T2 case: its number, title, and whether it moved in the last hour.
    cases = models.JSONField(default=list)
    transport = models.CharField(max_length=16, blank=True, default="")  # blank when not emailed

    class Meta:
        ordering = ["-created_at"]


class EvidenceAttachment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(Case, related_name="attachments", on_delete=models.PROTECT)
    filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=64)
    sha256 = models.CharField(max_length=64)
    content = models.BinaryField()
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)


class SubjectArea(models.Model):
    name = models.CharField(max_length=128, unique=True)
    description = models.TextField(blank=True)
    members = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True)

    def __str__(self):
        return self.name


class SmeEngagement(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    request_id = models.UUIDField(unique=True, default=uuid.uuid4)
    case = models.ForeignKey(Case, related_name="engagements", on_delete=models.PROTECT)
    target = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="sme_engagements")
    area = models.ForeignKey(SubjectArea, null=True, blank=True, on_delete=models.PROTECT)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="sme_requests")
    reason = models.TextField()
    evidence = models.ManyToManyField(CaseEvent)
    state = models.CharField(max_length=16, default="paged")
    paged_at = models.DateTimeField(default=timezone.now)
    ack_deadline = models.DateTimeField()
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="sme_acknowledgements")
    completed_at = models.DateTimeField(null=True, blank=True)
    action = models.TextField(blank=True)


class RcaProjection(models.Model):
    """The case's RCA: the review stage's document (#79). Content lives in `RcaSection`s; this row is
    the header: where the review stands, who finalized it, and the partner export's legal clearance."""
    case = models.OneToOneField(Case, related_name="rca_projection", on_delete=models.PROTECT)
    state = models.CharField(max_length=16, choices=[("draft", "Draft"), ("review", "In review"), ("final", "Final")], default="draft")
    sent_to_t3_at = models.DateTimeField(null=True, blank=True)
    finalized_at = models.DateTimeField(null=True, blank=True)
    finalized_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    legal_cleared_at = models.DateTimeField(null=True, blank=True)
    legal_cleared_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    legal_note = models.CharField(max_length=512, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class RcaSectionState(models.TextChoices):
    EMPTY = "empty", "Empty"
    AI_DRAFT = "ai_draft", "AI draft, check it"
    DRAFTED = "drafted", "Drafted"
    CHANGES_REQUESTED = "changes_requested", "Changes requested"
    APPROVED = "approved", "Approved"


class RcaSection(models.Model):
    """One section of the RCA with its own review state (#79). An AI draft waits in `ai_draft` until a
    person applies it; only T3 approves; editing an approved section sends it back to drafted."""
    projection = models.ForeignKey(RcaProjection, related_name="sections", on_delete=models.CASCADE)
    key = models.CharField(max_length=32)
    body = models.TextField(blank=True)
    ai_draft = models.TextField(blank=True)
    ai_provider = models.CharField(max_length=64, blank=True)
    state = models.CharField(max_length=20, choices=RcaSectionState.choices, default=RcaSectionState.EMPTY)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["projection", "key"], name="unique_rca_section")]


class RcaComment(models.Model):
    """A comment on an RCA section; a T3 change request is a comment of kind `changes_requested`."""
    section = models.ForeignKey(RcaSection, related_name="comments", on_delete=models.CASCADE)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    kind = models.CharField(max_length=20, default="comment")
    body = models.TextField()
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["at", "id"]


class CuratedEvent(models.Model):
    projection = models.ForeignKey(RcaProjection, related_name="selections", on_delete=models.PROTECT)
    event = models.ForeignKey(CaseEvent, on_delete=models.PROTECT)
    section = models.CharField(max_length=32, choices=[(s, s.replace("_", " ").title()) for s in ("detection", "impact", "escalation", "decision", "mitigation", "recovery", "communication", "root_cause")])
    note = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["projection", "event", "section"], name="unique_curated_event")]


class RemediationTask(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(Case, related_name="remediations", on_delete=models.PROTECT)
    title = models.CharField(max_length=512)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    due_date = models.DateField()
    state = models.CharField(max_length=16, choices=[("open", "Open"), ("in_progress", "In progress"), ("done", "Done")], default="open")
    verification = models.TextField(blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)


class OperationsHeartbeat(models.Model):
    name = models.CharField(max_length=32, primary_key=True)
    last_tick = models.DateTimeField(default=timezone.now)
    detail = models.JSONField(default=dict)


class EmailRoute(models.Model):
    """Who an inbound email is from, in Watch's terms (ADR-058). `sender` is an exact address
    (alice@customer.example) or a whole domain (customer.example); an exact address wins. The scope
    lands on the assessment the same way a webhook's customer/service/supplier fields do, so a
    supplier's mail fans out through ServiceDependency like any supplier signal."""
    sender = models.CharField(max_length=254, unique=True)
    customer = models.CharField(max_length=128, blank=True)
    service = models.CharField(max_length=128, blank=True)
    supplier = models.CharField(max_length=128, blank=True)
    active = models.BooleanField(default=True)
    note = models.CharField(max_length=512, blank=True)

    def save(self, *args, **kwargs):
        self.sender = self.sender.strip().lower().lstrip("@")
        super().save(*args, **kwargs)

    def __str__(self):
        scope = " / ".join(filter(None, [self.customer, self.service, self.supplier])) or "unscoped"
        return f"{self.sender} → {scope}"


class AssessmentCorrelation(models.Model):
    """A further condition an assessment is answering (ADR-060). A signal from another source (a
    supplier's status page while our own alert's assessment is open) attaches to it; recording its
    source and key here lets that source's later re-fire or recovery find the same assessment."""
    case = models.ForeignKey(Case, related_name="correlations", on_delete=models.PROTECT)
    source = models.CharField(max_length=128)
    key = models.CharField(max_length=256)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["case", "source", "key"],
                                               name="unique_assessment_correlation")]


class StatusPage(models.Model):
    """The capture allow-list (ADR-060): hosts whose pages Watch may load and screenshot as
    evidence. `host` covers itself and its subdomains (status.example.com, or example.com)."""
    supplier = models.CharField(max_length=128)
    host = models.CharField(max_length=253, unique=True)
    active = models.BooleanField(default=True)
    # ADR-065: Statuspage can't send headers, so its webhook URL carries this token.
    webhook_token = models.CharField(max_length=64, unique=True, blank=True, editable=False)

    def save(self, *args, **kwargs):
        self.host = self.host.strip().lower().removeprefix("https://").split("/")[0]
        if not self.webhook_token:
            import secrets
            self.webhook_token = secrets.token_urlsafe(24)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.supplier}: {self.host}"


class EvidenceCapture(models.Model):
    """One screenshot of a status page, taken once and filed on every assessment that cited it."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    url = models.URLField(max_length=2000)
    cases = models.ManyToManyField(Case, related_name="captures")
    state = models.CharField(max_length=16, default="queued")  # queued | running | done | failed
    requested_at = models.DateTimeField(auto_now_add=True)
    captured_at = models.DateTimeField(null=True, blank=True)
    final_url = models.URLField(max_length=2000, blank=True)
    error = models.TextField(blank=True)


class MonitoredSource(models.Model):
    """A signal source whose silence matters (ADR-062). Alert-only monitors are quiet when all is
    well, so a source proves it's alive by calling its heartbeat URL (or by sending any signal).
    Missing `max_silence_minutes` opens an assessment; the next sign of life records recovery."""
    name = models.CharField(max_length=128, unique=True)  # the `source` its signals carry
    token = models.CharField(max_length=64, unique=True, editable=False)
    max_silence_minutes = models.PositiveIntegerField(default=15)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    silent_since = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        if not self.token:
            import secrets
            self.token = secrets.token_urlsafe(24)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} (every {self.max_silence_minutes} min)"


class MaintenanceWindow(models.Model):
    """Planned work by a third party, a supplier or a customer (ADR-064); ours is race mode. Signals in scope still open or attach to
    assessments, annotated with the window, but automatic promotion is held until it ends. Scope is
    a supplier (which covers every customer/service depending on it) and/or a customer and service."""
    supplier = models.CharField(max_length=128, blank=True)
    customer = models.CharField(max_length=128, blank=True)
    service = models.CharField(max_length=128, blank=True)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    reason = models.CharField(max_length=512)
    created_by = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    # ADR-065: the supplier's own id when a status page announced it, so updates edit one window.
    external_id = models.CharField(max_length=128, blank=True, db_index=True)
    # Set when a responder ends the window early (or cancels it before it starts); `ends_at` is
    # then the moment it ended.
    ended_by = models.CharField(max_length=128, blank=True)

    @property
    def scope(self) -> str:
        return " / ".join(filter(None, [self.supplier, self.customer, self.service]))

    def __str__(self):
        scope = self.scope
        return f"{scope}: {self.starts_at:%Y-%m-%d %H:%M} → {self.ends_at:%H:%M} ({self.reason})"


class Timer(models.Model):
    """One deadline's values in highway and race mode (#77). What the timer is and what fires when
    it runs out live in `incidents.timers.CATALOG`; only the values are editable."""
    key = models.CharField(max_length=32, primary_key=True)
    highway_seconds = models.PositiveIntegerField()
    race_seconds = models.PositiveIntegerField()
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")

    def __str__(self):
        return f"{self.key}: {self.highway_seconds}s / race {self.race_seconds}s"


class TimerChange(models.Model):
    """Audit of a timer edit: who, old → new, and why (#77)."""
    timer = models.ForeignKey(Timer, related_name="changes", on_delete=models.CASCADE)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    old_highway = models.PositiveIntegerField()
    old_race = models.PositiveIntegerField()
    new_highway = models.PositiveIntegerField()
    new_race = models.PositiveIntegerField()
    reason = models.CharField(max_length=512)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-at", "-id"]


class RaceSuggestion(models.Model):
    """The AI proposing race mode (ADR-053 §2): it never switches; a T2 or T3 accepts or dismisses,
    and both are recorded so the proposer can be graded (ADR-050)."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reason = models.CharField(max_length=512)
    evidence = models.JSONField(default=dict)  # e.g. the cases whose triage triggered it
    state = models.CharField(max_length=12, default="open",
                             choices=[("open", "Open"), ("accepted", "Accepted"), ("dismissed", "Dismissed")])
    decided_by = models.CharField(max_length=128, blank=True, default="")
    decision_reason = models.CharField(max_length=512, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]



class EscalationGrade(models.Model):
    """A judgment grade from a review session (ADR-050 as amended): a person, usually working with an
    AI assistant over MCP and the stored grading prompt, grades one human escalation or one triage
    decision. Append-only: a later grade of the same subject supersedes, nothing is edited, and the
    Transition itself is never touched. Timing is never stored; it's computed from timestamps."""
    SUBJECTS = [("escalation", "Escalation"), ("triage", "Triage decision"), ("answer", "Answer")]
    GRADES = [("warranted", "Warranted"), ("premature", "Premature"), ("correct", "Correct"),
              ("missed", "Missed"), ("undetermined", "Undetermined")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey("Case", related_name="escalation_grades", on_delete=models.CASCADE)
    subject = models.CharField(max_length=12, choices=SUBJECTS)
    transition = models.ForeignKey("Transition", null=True, blank=True, related_name="grades", on_delete=models.CASCADE)
    triage = models.ForeignKey("TriageDecision", null=True, blank=True, related_name="grades", on_delete=models.CASCADE)
    part = models.CharField(max_length=16, blank=True, default="")  # an answer's part (ADR-085): responsibility, impact, fault_domain
    grade = models.CharField(max_length=12, choices=GRADES)
    justification = models.TextField()
    graded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    assisted_by = models.CharField(max_length=128, blank=True, default="")  # e.g. the AI model in the session
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]


class RouteContact(models.Model):
    """Who to tell when an answer routes to a supplier or a client (ADR-086). `name` matches the case's
    `supplier` or `customer`. A route only goes out at or above `min_impact`, so one client can be told
    about everything while another hears only about high impact."""
    KINDS = [("supplier", "Supplier"), ("client", "Client")]
    IMPACTS = [("low", "Low"), ("moderate", "Moderate"), ("high", "High")]
    kind = models.CharField(max_length=16, choices=KINDS)
    name = models.CharField(max_length=128)
    emails = models.JSONField(default=list, blank=True)
    feeds = models.JSONField(default=list, blank=True)  # status-feed slugs (ADR-078) that also get the message
    min_impact = models.CharField(max_length=16, choices=IMPACTS, default="low")
    active = models.BooleanField(default=True)
    note = models.CharField(max_length=512, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["kind", "name"], name="route_contact_unique")]

    def recipients(self) -> list[str]:
        return [*self.emails, *(f"feed:{slug}" for slug in self.feeds)]

    def __str__(self):
        return f"{self.kind} {self.name} (from {self.min_impact})"


class RouteAction(models.Model):
    """One action the answer routed to (ADR-086): a draft a person can edit, send or cancel while its
    timer runs, done by the operations sweep when it runs out. Messages are handed to communications,
    whose own review window then applies; bugs and on-call pages are done from here."""
    KINDS = [("notify_supplier", "Tell the supplier"), ("notify_client", "Tell the client"),
             ("open_bug", "Open a bug"), ("page_oncall", "Page the on-call engineer")]
    STATES = [(s, s.capitalize()) for s in ("draft", "done", "cancelled", "failed", "skipped")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(Case, related_name="routes", on_delete=models.CASCADE)
    kind = models.CharField(max_length=24, choices=KINDS)
    state = models.CharField(max_length=16, choices=STATES, default="draft")
    summary = models.CharField(max_length=255, blank=True)
    body = models.TextField(blank=True)
    deadline = models.DateTimeField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=1)
    ref = models.CharField(max_length=128, blank=True)  # the bug's key, or the communication's id
    error = models.TextField(blank=True)
    decided_by = models.CharField(max_length=128, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["state", "deadline"], name="route_due_idx")]



class QuietFlag(models.Model):
    """A service's telemetry quiet-mode flag (ADR-088): where it lives, and the values for quiet and
    lifted. The flag holds the lowest log level the service emits (debug, info, warn, error, fatal).
    Watch only ever changes these per-service flags, never the master `telemetry-quiet-mode`."""
    PROVIDERS = [("appconfig", "AWS AppConfig"), ("launchdarkly", "LaunchDarkly")]
    service = models.CharField(max_length=128, unique=True)
    provider = models.CharField(max_length=16, choices=PROVIDERS)
    flag_key = models.CharField(max_length=128)  # e.g. telemetry-quiet-mode-acme
    environment = models.CharField(max_length=64, blank=True)  # LaunchDarkly environment key
    lifted_value = models.CharField(max_length=32, default="debug")
    active = models.BooleanField(default=True)
    note = models.CharField(max_length=512, blank=True)

    def __str__(self):
        return f"{self.service}: {self.flag_key} ({self.get_provider_display()})"


class TelemetryLift(models.Model):
    """One lift of a service's quiet mode for a case (ADR-088): it lasts while the case is open, up to a
    hard limit, and the operations sweep restores the earlier value when either ends. If the flag was
    changed by hand meanwhile, Watch leaves it as it is and says so."""
    STATES = [("active", "Active"), ("restored", "Restored"), ("released", "Released"),
              ("left", "Left as changed"), ("failed", "Failed")]
    REASONS = [("case", "the case's service"), ("evidence", "named by the evidence"), ("person", "added by hand")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(Case, related_name="telemetry_lifts", on_delete=models.CASCADE)
    quiet_flag = models.ForeignKey(QuietFlag, related_name="lifts", on_delete=models.PROTECT)
    why = models.CharField(max_length=16, choices=REASONS)
    state = models.CharField(max_length=16, choices=STATES, default="active")
    previous_value = models.CharField(max_length=64, blank=True)
    lifted_value = models.CharField(max_length=64, blank=True)
    lifted_by = models.CharField(max_length=128)
    lifted_at = models.DateTimeField(default=timezone.now)
    hard_limit_at = models.DateTimeField()
    ended_by = models.CharField(max_length=128, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ["lifted_at"]
        indexes = [models.Index(fields=["state", "hard_limit_at"], name="lift_due_idx")]
        constraints = [models.UniqueConstraint(fields=["case", "quiet_flag"], condition=models.Q(state="active"),
                                               name="one_active_lift_per_case_flag")]

    def __str__(self):
        return f"{self.quiet_flag.service} lifted for {self.case.number} [{self.state}]"
