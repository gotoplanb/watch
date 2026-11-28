"""
Idempotent intake (ADR-002 / ADR-009).

Dedupe key = source-provided event id when present, else sha256 over a normalized
payload (volatile fields stripped). Dedupe is scoped to open cases via the partial unique
constraint `uniq_open_case_dedupe_key` + an ON CONFLICT DO NOTHING create (ADR-069 §7). Direct
intake opens a case straight at the incident stage.

This module is hermetic: pure functions + one DB write, testable with no Docker or
network (spec §6).
"""
import hashlib
import json

from django.conf import settings

from django.utils import timezone

from . import events, numbering, services
from .models import OPEN_STAGES, AssessmentStatus, Case, CaseStage, Tier


def normalize_payload(payload: dict) -> dict:
    """Strip per-delivery volatile fields so retries hash identically (ADR-009)."""
    volatile = set(settings.INTAKE_VOLATILE_FIELDS)
    return {k: v for k, v in payload.items() if k not in volatile}


def compute_dedupe_key(payload: dict, source_event_id: str | None) -> str:
    if source_event_id:
        return f"src:{source_event_id}"
    normalized = json.dumps(normalize_payload(payload), sort_keys=True, separators=(",", ":"))
    return "sha:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def create_incident_idempotent(
    *, source: str, payload: dict, title: str, source_event_id: str | None = None,
    dedupe_key: str | None = None
) -> tuple[Case, bool]:
    """Open a case at the incident stage. Returns (case, created).

    `created=False` means a retry/redelivery hit an already-open case with the same key, an
    idempotent no-op (ADR-009). A re-fire after the case closed is not blocked by the partial
    constraint, so it opens a new case.

    `dedupe_key` overrides the computed key for callers whose identity isn't the payload; the
    check bridge dedupes on the check subject (ADR-036).
    """
    if dedupe_key is None:
        dedupe_key = compute_dedupe_key(payload, source_event_id)

    # The UUID PK is generated client-side (default=uuid4), so we keep our candidate id to tell
    # "we inserted it" from "we hit an existing open row".
    now = timezone.now()
    candidate = Case(
        number="", source=source, payload=payload, title=title, dedupe_key=dedupe_key,
        stage=CaseStage.INCIDENT, assessment_status=AssessmentStatus.PROMOTED, promoted_at=now,
        signal_at=now, assignee=services.on_call_user(Tier.T1),  # auto-route to T1 on-call
    )
    candidate_id = candidate.id

    # bulk_create(ignore_conflicts=True) issues INSERT ... ON CONFLICT DO NOTHING, race-safe
    # across concurrent consumers (the partial unique index is the authority). The number is
    # assigned after, so a losing retry doesn't burn one.
    candidate.number = f"pending-{candidate_id}"
    Case.objects.bulk_create([candidate], ignore_conflicts=True)

    live = Case.objects.filter(dedupe_key=dedupe_key, stage__in=OPEN_STAGES).first()
    if live is None:  # pragma: no cover - defensive: row closed between insert and read
        case, created = Case.objects.get(pk=candidate_id), True
    else:
        case, created = live, (live.id == candidate_id)

    if created:
        case.number = numbering.next_number("CASE")
        case.save(update_fields=["number", "updated_at"])
        events.emit("case.opened", {
            "case_id": str(case.id), "number": case.number, "stage": case.stage,
            "title": case.title, "source": case.source,
        })
    return case, created


def open_incident(**kwargs) -> tuple[Case, bool]:
    """Direct intake's full path: open the case at the incident stage and, when it's new, start its
    escalation engine, which records the T1 timer and pages T1 (one path, shared with promotion)."""
    case, created = create_incident_idempotent(**kwargs)
    if created:
        from .assessments import start_engine
        start_engine(case.pk)
        case.refresh_from_db()
    return case, created
