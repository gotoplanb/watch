"""The assessing stage of a case (ADR-054, ADR-069): decisions, evidence, and promotion to the
incident stage. No customer communication is sent here."""
import hashlib
import json
import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import events, timers
from .models import (
    OPEN_STAGES,
    AssessmentConfidence,
    AssessmentStatus,
    AssessmentVerdict,
    Case,
    CaseEvent,
    CaseStage,
    Tier,
)

logger = logging.getLogger(__name__)


class AssessmentConflict(ValueError):
    pass


def append(case, kind, body, actor="system", data=None):
    return CaseEvent.objects.create(case=case, kind=kind, body=body, actor=actor, data=data or {})


def _open(case):
    if case.stage != CaseStage.ASSESSING or case.assessment_status in {AssessmentStatus.NO_ISSUE,
                                                                        AssessmentStatus.PROMOTED}:
        raise AssessmentConflict("This case is no longer being assessed.")


def dedupe_key(*, title, source, signal, customer="", service="", supplier="", payload=None,
               source_event_id=None, **_ignored):
    """One delivery's identity: the source's event id, else the content, scoped to the source."""
    identity = source_event_id or json.dumps(
        [title, signal, customer, service, supplier, payload or {}], sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(f"{source}\0{identity}".encode()).hexdigest()


@transaction.atomic
def receive(*, title, source, signal, customer="", service="", supplier="", payload=None,
            source_event_id=None, signal_at=None, actor="system", assignee=None, correlation_key=""):
    """Open a case at the assessing stage. Delivery dedupe is source-scoped and covers open cases
    (ADR-069 §7): a retry while the case is open is a no-op; the same delivery after it closed opens
    a new case."""
    payload = payload or {}
    dedupe = dedupe_key(title=title, source=source, signal=signal, customer=customer, service=service,
                        supplier=supplier, payload=payload, source_event_id=source_event_id)
    live = Case.objects.filter(dedupe_key=dedupe, stage__in=OPEN_STAGES).first()
    if live:
        return live, False
    try:
        with transaction.atomic():
            case = Case.objects.create(
                dedupe_key=dedupe, title=title, source=source, signal=signal, payload=payload,
                customer=customer, service=service, supplier=supplier,
                signal_at=signal_at or timezone.now(), assignee=assignee, correlation_key=correlation_key,
                assessment_due_at=timezone.now() + timedelta(seconds=timers.seconds("assessment_sla")))
    except IntegrityError:  # pragma: no cover - a concurrent delivery won the insert
        return Case.objects.get(dedupe_key=dedupe, stage__in=OPEN_STAGES), False
    append(case, "signal_received", signal, actor,
           {"source": source, "signal_at": case.signal_at.isoformat(), "payload": payload})
    return case, True


@transaction.atomic
def add_evidence(pk, *, actor, summary, query="", result="", source="operator"):
    case = Case.objects.select_for_update().get(pk=pk)
    _open(case)
    if not summary.strip() or not result.strip():
        raise ValueError("Evidence needs a summary and a recorded result.")
    event = append(case, "evidence_added", summary.strip(), actor,
                   {"query": query, "result": result, "source": source, "execution": "operator_recorded"})
    invalidate_conclusion(case)
    return event


def revoke_draft_automation(case):
    for mail in case.communications.select_for_update().filter(state="review", auto_send=True):
        mail.auto_send = False
        mail.save(update_fields=["auto_send"])
        append(case, "communication_review_required", "Assessment evidence changed; automatic delivery revoked until a responder reviews a new revision.",
               data={"communication_id": str(mail.pk), "revision": mail.revision})


def invalidate_conclusion(case):
    revoke_draft_automation(case)
    if case.assessment_status in {AssessmentStatus.NO_ISSUE, AssessmentStatus.PROMOTED}:
        return
    case.assessment_status = AssessmentStatus.INVESTIGATING
    case.verdict, case.confidence, case.conclusion = "unknown", "unknown", ""
    case.save(update_fields=["assessment_status", "verdict", "confidence", "conclusion", "updated_at"])


@transaction.atomic
def conclude(pk, *, actor, verdict, confidence, reason):
    case = Case.objects.select_for_update().get(pk=pk)
    _open(case)
    if verdict not in AssessmentVerdict.values or confidence not in AssessmentConfidence.values:
        raise ValueError("Choose a valid verdict and confidence.")
    if not reason.strip():
        raise ValueError("Record the evidence-backed reasoning.")
    evidence = list(case.history.filter(kind="evidence_added").values_list("pk", flat=True))
    if verdict != AssessmentVerdict.UNKNOWN and not evidence:
        raise ValueError("Record evidence before concluding whether degradation exists.")
    revoke_draft_automation(case)
    case.verdict, case.confidence, case.conclusion = verdict, confidence, reason.strip()
    case.assessment_status = AssessmentStatus.INVESTIGATING
    case.save(update_fields=["verdict", "confidence", "conclusion", "assessment_status", "updated_at"])
    append(case, "conclusion_recorded", reason.strip(), actor,
           {"verdict": verdict, "confidence": confidence, "evidence_ids": evidence})
    events.emit("case.concluded", {"case_id": str(case.pk), "verdict": verdict, "confidence": confidence,
                                   "actor": actor})
    return case


@transaction.atomic
def dispose(pk, *, actor, outcome, reason):
    """Monitor, or close the case with no issue."""
    case = Case.objects.select_for_update().get(pk=pk)
    _open(case)
    if not reason.strip():
        raise ValueError("Record a reason for the disposition.")
    if outcome == AssessmentStatus.NO_ISSUE:
        if case.verdict != AssessmentVerdict.NO_ISSUE:
            raise ValueError("A no-issue conclusion is required before closing without an incident.")
        case.closed_at = timezone.now()
        case.stage, case.outcome = CaseStage.CLOSED, "no_issue"
    elif outcome != AssessmentStatus.MONITORING:
        raise ValueError("Choose monitoring or close with no issue.")
    case.assessment_status = outcome
    case.save(update_fields=["assessment_status", "stage", "outcome", "closed_at", "updated_at"])
    append(case, "closed_no_issue" if outcome == AssessmentStatus.NO_ISSUE else "monitoring_started",
           reason.strip(), actor)
    if outcome == AssessmentStatus.NO_ISSUE:
        events.emit("case.closed", {"case_id": str(case.pk), "outcome": "no_issue", "actor": actor})
    return case


@transaction.atomic
def comment(pk, *, actor, body):
    case = Case.objects.select_for_update().get(pk=pk)
    if not body.strip():
        raise ValueError("Write a comment first.")
    event = append(case, "comment", body.strip(), actor)
    case.save(update_fields=["updated_at"])
    return event


@transaction.atomic
def promote(pk, *, actor, reason, policy_reason="", dispatch=True):
    """Move the case to the incident stage (ADR-069): same row, same history, and the incident clock
    starts here. Returns (case, promoted_now)."""
    from . import services

    case = Case.objects.select_for_update().get(pk=pk)
    if not dispatch and not (settings.DEBUG and settings.ESCALATION_LOCAL_MODE):
        raise ValueError("Exercise promotion requires local development settings.")
    if case.promoted_at:
        return case, False
    _open(case)
    if not reason.strip():
        raise ValueError("Record why an incident is warranted.")
    evidence = list(case.history.filter(kind="evidence_added").values_list("pk", flat=True))
    if not policy_reason.strip() and (case.verdict != AssessmentVerdict.DEGRADED or not evidence):
        raise ValueError("Promotion needs evidence of degradation or an explicit immediate-incident policy reason.")
    now = timezone.now()
    case.stage, case.assessment_status, case.promoted_at = CaseStage.INCIDENT, AssessmentStatus.PROMOTED, now
    case.current_tier, case.assignee = Tier.T1, services.on_call_user(Tier.T1)
    case.save(update_fields=["stage", "assessment_status", "promoted_at", "current_tier", "assignee", "updated_at"])
    append(case, "incident_promoted", f"Promoted to incident: {reason.strip()}", actor,
           {"evidence_ids": evidence, "policy_reason": policy_reason.strip(),
            "incident_clock_started_at": now.isoformat()})
    # All durable writes above precede engine dispatch. The execution name is case-id based; a
    # failed dispatch is explicit and retryable, never a silent success or a second execution.
    if dispatch:
        events.emit("case.promoted", {"case_id": str(case.pk), "number": case.number,
                                      "title": case.title, "source": case.source})
        transaction.on_commit(lambda: start_engine(case.pk))
    else:
        case.escalation_execution_arn = f"local:exercise:{case.pk}"
        case.save(update_fields=["escalation_execution_arn", "updated_at"])
        append(case, "exercise_loaded", "Local exercise snapshot; paging and external execution were not dispatched.")
    return case, True


@transaction.atomic
def start_engine(pk, *, force=False):
    """Start the case's escalation execution at T1, with backoff on failure."""
    from . import escalation, services

    case = Case.objects.select_for_update().get(pk=pk)
    if case.escalation_execution_arn or case.stage != CaseStage.INCIDENT or case.current_tier != Tier.T1:
        return
    now = timezone.now()
    if not force and case.engine_start_retry_at and case.engine_start_retry_at > now:
        return
    try:
        arn = escalation.start_escalation(case)
    except Exception as exc:
        case.engine_start_failures += 1
        delay = min(900, 30 * 2 ** min(case.engine_start_failures - 1, 5))
        case.engine_start_retry_at = now + timedelta(seconds=delay)
        case.save(update_fields=["engine_start_failures", "engine_start_retry_at"])
        if case.engine_start_failures == 1 and not case.history.filter(kind="escalation_start_failed").exists():
            append(case, "escalation_start_failed", "Incident started; the escalation engine could not start. Automatic retries back off; an operator can retry now.",
                   data={"error_type": type(exc).__name__, "retry_at": case.engine_start_retry_at.isoformat()})
        logger.warning("Escalation start failed case=%s error_type=%s retry_at=%s", case.pk,
                       type(exc).__name__, case.engine_start_retry_at.isoformat())
        return
    case.engine_start_retry_at = None
    case.escalation_execution_arn = arn
    case.save(update_fields=["engine_start_retry_at", "escalation_execution_arn", "updated_at"])
    append(case, "escalation_started", "Incident escalation engine started at T1.",
           data={"attempts": case.engine_start_failures + 1})
    if settings.ESCALATION_LOCAL_MODE:
        services.record_tier_token(case.pk, "T1", f"local:{case.pk}:T1")
    services.page_on_tier_entry(case, Tier.T1)
