"""Independent deadline items; each action rechecks locked state before writing.

The direct SLA sweep is a local-development substitute for the cloud state machine,
not a second cloud escalation engine (ADR-001/007).
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import (
    assessments,
    assistant,
    automation,
    communications,
    escalation,
    feed_webhooks,
    heartbeats,
    hooks,
    irm_schedule,
    quiet,
    routes,
    services,
    supplier_events,
    timers,
)
from .models import (
    Case,
    CaseStage,
    Communication,
    DiagnosticRun,
    OperationsHeartbeat,
    RouteAction,
    SmeEngagement,
    Tier,
)

logger = logging.getLogger(__name__)

DEADLINE_ACTOR = "system:deadline"
T2_ROUTE_REASON = "Confirmed impact: configured Tier 2 routing."


def _sweep(ids, action, counts, counter=None):
    # Slicing a queryset (or list) yields a value that is fully materialized on first
    # iteration, so no cursor stays open across the per-item write transactions.
    for pk in ids[:100]:
        try:
            # A failed database write must not poison the next item's transaction.
            with transaction.atomic():
                changed = action(pk)
            if counter:
                counts[counter] += bool(changed)
        except Exception:
            counts["errors"] += 1
            logger.exception("Operations item failed action=%s id=%s", counter or getattr(action, "__name__", type(action).__name__), pk)


def _expire_assessment(pk, cutoff):
    row = Case.objects.select_for_update().get(pk=pk)
    if row.automation_state == "running" and row.updated_at < cutoff:
        row.automation_state = "failed"
        row.save(update_fields=["automation_state", "updated_at"])
        assessments.append(row, "automation_failed", "Worker lease expired. Review retained evidence and retry automated assessment.", DEADLINE_ACTOR)


def _expire_run(pk, cutoff, now):
    run = DiagnosticRun.objects.select_for_update().get(pk=pk)
    if run.state == "running" and run.started_at < cutoff:
        run.state, run.error, run.finished_at = "failed", "Worker lease expired; run the saved check again.", now
        run.save(update_fields=["state", "error", "finished_at"])
        assessments.append(run.case, "query_failed", run.error, DEADLINE_ACTOR, {"run_id": str(run.pk)})


def _expire_handoff(pk):
    item = SmeEngagement.objects.select_for_update().get(pk=pk)
    if item.state != "paged" or item.acknowledged_at:
        return False
    item.state = "overdue"
    item.save(update_fields=["state"])
    assessments.append(item.case, "sme_page_expired", "Specialist acknowledgement deadline elapsed; incident escalation clock continues.",
                       DEADLINE_ACTOR, {"engagement_id": str(item.pk)})
    return True


def _route_to_t2(pk):
    row = Case.objects.select_for_update().get(pk=pk)
    if row.stage != CaseStage.INCIDENT or row.current_tier != "T1" or not row.escalation_execution_arn or row.history.filter(kind="automatic_t2_route").exists():
        return
    if not settings.ESCALATION_LOCAL_MODE and not row.current_task_token:
        return
    escalation.send_outcome(row, escalation.OUTCOME_ESCALATE, actor=automation.AUTOMATION_ACTOR, reason=T2_ROUTE_REASON)
    if settings.ESCALATION_LOCAL_MODE:
        services.escalate(row.pk, actor=automation.AUTOMATION_ACTOR, reason=T2_ROUTE_REASON, from_tier="T1")
    assessments.append(row, "automatic_t2_route", "Confirmed impact routed to Tier 2 through the incident engine.", automation.AUTOMATION_ACTOR)


def _expire_local_tier(pk, now):
    case = Case.objects.select_for_update().get(pk=pk)
    if case.stage != CaseStage.INCIDENT or not case.sla_deadline_at or case.sla_deadline_at > now:
        return False
    if case.current_tier == Tier.T3:
        case.sla_deadline_at = None
        case.save(update_fields=["sla_deadline_at"])
        assessments.append(case, "escalation_exhausted", "Tier 3 SLA expired. No higher tier is available; operator action is required.", DEADLINE_ACTOR)
    else:
        services.escalate(pk, actor="system:auto-escalation", reason="Tier SLA deadline expired.",
                          from_tier=case.current_tier)
    return True


def _schedule_recheck(pk, now):
    """Give a monitoring assessment covered by a policy its next recheck time (ADR-061)."""
    row = Case.objects.select_for_update().get(pk=pk)
    if row.assessment_status != "monitoring" or row.next_recheck_at is not None:
        return False
    policy = automation.policy_for(row)
    if policy is None or policy.recheck_minutes == 0:  # 0 turns rechecks off; blank = the catalog
        return False
    row.next_recheck_at = now + timedelta(seconds=timers.seconds("recheck", policy=policy))
    row.save(update_fields=["next_recheck_at"])
    return True


def _recheck_due(pk):
    """Rerun the policy's checks for a monitoring assessment whose recheck time has come."""
    row = Case.objects.select_for_update().get(pk=pk)
    row.next_recheck_at = None
    row.save(update_fields=["next_recheck_at"])
    if row.assessment_status != "monitoring" or not automation.recheck(row):
        return False
    assessments.append(row, "recheck_requested", "Timed recheck while monitoring: rerunning the policy's checks.",
                       DEADLINE_ACTOR)
    return True


def _expire_assessment_sla(pk, now):
    """The assessment SLA ran out with the case still assessing (#77): page the T2 on call once and
    give them the case. Automation and T1 can still conclude; T2 now knows it's waiting."""
    row = Case.objects.select_for_update().get(pk=pk)
    if (row.stage != CaseStage.ASSESSING or row.assessment_escalated_at or not row.assessment_due_at
            or row.assessment_due_at > now):
        return False
    t2 = services.on_call_user(Tier.T2)
    row.assessment_escalated_at = now
    fields = ["assessment_escalated_at", "updated_at"]
    if t2:
        row.assignee = t2
        fields.append("assignee")
    row.save(update_fields=fields)
    who = f"paged {t2.username} (T2 on call)" if t2 else "no T2 on call: paged the T2 rota"
    assessments.append(row, "assessment_sla_expired",
                       f"Assessment SLA ran out with the case still assessing; {who}.", DEADLINE_ACTOR,
                       {"due_at": row.assessment_due_at.isoformat(), "paged": t2.username if t2 else None})
    services.page_on_tier_entry(row, Tier.T2)
    return True


def tick():
    counts = {"communications": 0, "handoffs": 0, "escalations": 0, "rechecks": 0, "silent": 0,
              "assessment_slas": 0, "nudges": 0, "update_drafts": 0, "digests": 0, "feed_replies": 0,
              "routes": 0, "errors": 0}
    now = timezone.now()
    cutoff = now - timedelta(hours=1)
    _sweep(Case.objects.filter(automation_state="running", updated_at__lt=cutoff).values_list("pk", flat=True),
           lambda pk: _expire_assessment(pk, cutoff), counts)
    _sweep(DiagnosticRun.objects.filter(state="running", started_at__lt=cutoff).values_list("pk", flat=True),
           lambda pk: _expire_run(pk, cutoff, now), counts)
    _sweep(Communication.objects.filter(state="review", review_deadline__lte=now).values_list("pk", flat=True),
           lambda pk: communications.send(pk, actor=DEADLINE_ACTOR, automatic=True), counts, "communications")
    _sweep(RouteAction.objects.filter(state="draft", deadline__lte=now).values_list("pk", flat=True),
           lambda pk: routes.run_due(pk, now), counts, "routes")  # ADR-086: the answer's routes
    _sweep(Case.objects.filter(stage=CaseStage.ASSESSING, verdict="no_issue", automation_policy__auto_close_no_issue=True).exclude(assessment_status__in=["no_issue", "promoted"]).values_list("pk", flat=True),
           automation.finalize_no_issue, counts)
    _sweep(SmeEngagement.objects.filter(state="paged", ack_deadline__lte=now).values_list("pk", flat=True),
           _expire_handoff, counts, "handoffs")
    _sweep(Case.objects.filter(stage=CaseStage.INCIDENT, escalation_execution_arn="").filter(
               Q(engine_start_retry_at__isnull=True) | Q(engine_start_retry_at__lte=now)).values_list("pk", flat=True),
           assessments.start_engine, counts)
    _sweep(Case.objects.filter(stage=CaseStage.INCIDENT, automation_policy__route_to_t2=True, current_tier="T1").values_list("pk", flat=True),
           _route_to_t2, counts)
    monitoring = Case.objects.filter(stage=CaseStage.ASSESSING, assessment_status="monitoring").exclude(customer="").exclude(service="")
    _sweep(monitoring.filter(next_recheck_at__isnull=True).exclude(automation_state__in=["queued", "running"])
           .values_list("pk", flat=True), lambda pk: _schedule_recheck(pk, now), counts)
    _sweep(monitoring.filter(next_recheck_at__lte=now).values_list("pk", flat=True), _recheck_due, counts, "rechecks")
    _sweep(heartbeats.overdue(now), lambda pk: heartbeats.check_silence(pk, now), counts, "silent")
    _sweep(Case.objects.filter(stage=CaseStage.ASSESSING, assessment_escalated_at__isnull=True,
                               assessment_due_at__lte=now).values_list("pk", flat=True),
           lambda pk: _expire_assessment_sla(pk, now), counts, "assessment_slas")
    assistant.run(now, counts)  # ADR-051: T1 nudges, update drafts, the T2 digest (each flag-gated)
    quiet.run(now, counts)  # ADR-088: lift telemetry quiet mode for open cases, restore it after
    supplier_events.run(now, counts)  # ADR-082: follow suppliers' MCP Events (flag-gated, beta)
    feed_webhooks.run(now, counts)  # ADR-083: webhook delivery for status feeds (flag-gated, beta)
    try:
        counts["hook_retries"] = hooks.retry_due(now)  # ADR-073: at-least-once delivery
    except Exception:
        counts["errors"] += 1
        logger.exception("Hook retries failed")
    try:
        irm_schedule.sync_if_due(now)  # ADR-066 §7; a no-op unless IRM schedules are configured
    except Exception:
        counts["errors"] += 1
        logger.exception("IRM schedule sync failed")
    if settings.ESCALATION_LOCAL_MODE:
        _sweep(Case.objects.filter(stage=CaseStage.INCIDENT, escalation_execution_arn__startswith="local:execution:", sla_deadline_at__lte=now).values_list("pk", flat=True),
               lambda pk: _expire_local_tier(pk, now), counts, "escalations")
    OperationsHeartbeat.objects.update_or_create(name="operations", defaults={"last_tick": timezone.now(), "detail": counts})
    return counts
