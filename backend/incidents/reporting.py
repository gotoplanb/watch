"""Separate signal/assessment cohorts from confirmed incident timing and communication SLAs."""
from collections import Counter, defaultdict
from datetime import timedelta
from statistics import mean, median, quantiles

from django.conf import settings
from django.utils import timezone

from . import answers
from .models import Case, CaseEvent, Communication, EscalationGrade, RemediationTask, Transition


def _average(values):
    return round(mean(values) / 60, 2) if values else None


def _percent(part, total):
    return round(part / total * 100, 1) if total else None


def _scope(*, customer, service, supplier, severity, include_examples):
    scope = Case.objects.all()
    for key, value in (("customer", customer), ("service", service), ("supplier", supplier), ("severity", severity)):
        if value:
            scope = scope.filter(**{key: value})
    if not include_examples:
        scope = scope.exclude(pk__in=Case.objects.filter(payload__fixture=True).values("pk")).exclude(pk__in=Case.objects.filter(payload__original_payload__fixture=True).values("pk"))
    return scope


def _first_transitions(ids):
    """First acknowledgement and first resolution per case."""
    acks, resolutions = {}, {}
    for item in Transition.objects.filter(case_id__in=ids).order_by("at", "pk"):
        if item.from_tier == item.to_tier and item.from_status == item.to_status == "OPEN":
            acks.setdefault(item.case_id, item.at)
        if item.to_status == "RESOLVED":
            resolutions.setdefault(item.case_id, item.at)
    return acks, resolutions


def _clock_seconds(event_times, row):
    at = event_times.get(row.pk)
    return (at - row.promoted_at).total_seconds() if at else None


def _incident_clocks(incident_cohort, acks, resolutions, by_supplier):
    """Return (ack_seconds, resolve_seconds, invalid_clocks); feeds supplier MTTR durations."""
    ack_seconds, resolve_seconds, invalid_clocks = [], [], 0
    for row in incident_cohort:
        for event_times, values in ((acks, ack_seconds), (resolutions, resolve_seconds)):
            seconds = _clock_seconds(event_times, row)
            if seconds is None:
                continue
            if seconds < 0:
                invalid_clocks += 1
                continue
            values.append(seconds)
            if event_times is resolutions:
                by_supplier[row.supplier or "Unassigned"]["durations"].append(seconds)
    return ack_seconds, resolve_seconds, invalid_clocks


def _incident_counts(incident_cohort):
    """Return (by_supplier, timeline, severity_counts, recurrence) counters."""
    by_supplier = defaultdict(lambda: {"incidents": 0, "durations": []})
    timeline, severity_counts, recurrence = Counter(), Counter(), Counter()
    for row in incident_cohort:
        severity_counts[row.severity] += 1
        timeline[row.promoted_at.date().isoformat()] += 1
        by_supplier[row.supplier or "Unassigned"]["incidents"] += 1
        if row.recurrence_key:
            recurrence[row.recurrence_key] += 1
    return by_supplier, timeline, severity_counts, recurrence


def _assessment_review(assessment_cohort):
    """Return (auto_no_issue, human_reviewed)."""
    auto_no_issue, human_reviewed = 0, 0
    for row in assessment_cohort:
        human = any(not event.actor.startswith("system") for event in row.history.all())
        human_reviewed += human
        if row.assessment_status == "no_issue" and not human:
            auto_no_issue += 1
    return auto_no_issue, human_reviewed


def _records(assessment_cohort, incident_cohort):
    rows = sorted({r.pk: r for r in assessment_cohort + incident_cohort}.values(), key=lambda r: r.created_at, reverse=True)[:100]
    return [{"id": str(row.pk), "number": row.number, "title": row.title, "customer": row.customer,
             "service": row.service, "source": row.source, "stage": row.stage,
             "status": row.assessment_status} for row in rows]


def _minutes(values, how):
    if not values:
        return None
    if how == "p90":
        return round((quantiles(values, n=10)[-1] if len(values) > 1 else values[0]) / 60, 1)
    return round(median(values) / 60, 1)


def _first_acts(ids):
    """The first act per case (ADR-085): a page that went out, a sent communication, a specialist engaged."""
    first = {}
    for event in CaseEvent.objects.filter(case_id__in=ids, kind__in=answers.ACT_KINDS).order_by("occurred_at", "pk"):
        if event.kind == "tier_paged" and event.data.get("ok") is False:
            continue
        first.setdefault(event.case_id, event.occurred_at)
    return first


def _answer_quality(ids):
    """Latest grade per case and part; a case's answer is right when nothing graded was missed and at
    least one part was graded correct."""
    latest = {(g.case_id, g.part): g.grade for g in EscalationGrade.objects.filter(case_id__in=ids, subject="answer")
              .order_by("created_at")}
    parts = {part: Counter() for part in answers.PARTS}
    by_case = defaultdict(list)
    for (case_id, part), grade in latest.items():
        parts[part][grade] += 1
        by_case[case_id].append(grade)
    right = sum("missed" not in grades and "correct" in grades for grades in by_case.values())
    return {"graded": len(by_case), "right": right, "right_percent": _percent(right, len(by_case)),
            "parts": {part: {**{g: c[g] for g in ("correct", "missed", "undetermined")},
                             "percent": _percent(c["correct"], c["correct"] + c["missed"])} for part, c in parts.items()}}


def _answers(cohort):
    """The three measures side by side (ADR-085), never blended: time to answer, answer quality, time to act."""
    answered = [row for row in cohort if row.answered_at]
    acts = _first_acts([row.pk for row in answered])
    to_answer = [(row.answered_at - row.created_at).total_seconds() for row in answered]
    to_act = [max(0.0, (acts[row.pk] - row.answered_at).total_seconds())
              for row in answered if row.impact != "none" and row.pk in acts]
    return {"cases": len(cohort), "answered": len(answered), "unanswered": len(cohort) - len(answered),
            "answered_by_triage": sum(row.answered_by.startswith("system") for row in answered),
            "median_minutes_to_answer": _minutes(to_answer, "median"), "p90_minutes_to_answer": _minutes(to_answer, "p90"),
            "acted": len(to_act), "median_minutes_to_act": _minutes(to_act, "median"),
            "p90_minutes_to_act": _minutes(to_act, "p90"),
            "quality": _answer_quality([row.pk for row in answered]), "impact_scale": settings.IMPACT_SCALE}


def summarize(*, days=30, customer="", service="", supplier="", severity="", include_examples=False):
    start, end = timezone.now() - timedelta(days=days), timezone.now()
    scope = _scope(customer=customer, service=service, supplier=supplier, severity=severity,
                   include_examples=include_examples)
    # Assessed cases started from a signal; direct-intake cases began at the incident stage.
    assessment_cohort = list(scope.filter(created_at__gte=start, created_at__lte=end).exclude(signal="")
                             .prefetch_related("history"))
    incident_cohort = list(scope.filter(promoted_at__gte=start, promoted_at__lte=end))
    acks, resolutions = _first_transitions([row.pk for row in incident_cohort])
    by_supplier, timeline, severity_counts, recurrence = _incident_counts(incident_cohort)
    ack_seconds, resolve_seconds, invalid_clocks = _incident_clocks(incident_cohort, acks, resolutions, by_supplier)
    outcomes = Counter(row.assessment_status for row in assessment_cohort)
    auto_no_issue, human_reviewed = _assessment_review(assessment_cohort)
    mails = list(Communication.objects.filter(case__in=scope, created_at__gte=start, created_at__lte=end))
    sent = [mail for mail in mails if mail.state == "sent"]
    overdue = sum(mail.state in {"review", "expired"} and mail.sla_deadline < end for mail in mails)
    auto_sent = sum(mail.is_automatic for mail in sent)
    corrective = RemediationTask.objects.filter(case__in=scope)
    incident_pks = [row.pk for row in incident_cohort]
    final_rcas = scope.filter(pk__in=incident_pks, rca_projection__state="final").count()
    for value in by_supplier.values():
        value["mttr_minutes"] = _average(value.pop("durations"))
    total = len(assessment_cohort)
    return {
        "days": days, "start": start.isoformat(), "end": end.isoformat(), "assessments": total,
        "incidents": len(incident_cohort), "outcomes": dict(outcomes),
        "conversion_percent": _percent(outcomes["promoted"], total),
        "automatic_no_issue": auto_no_issue, "human_reviewed": human_reviewed,
        "automation_percent": _percent(auto_no_issue, total),
        "mtta_minutes": _average(ack_seconds), "mttr_minutes": _average(resolve_seconds),
        "acknowledged_sample": len(ack_seconds), "resolved_sample": len(resolve_seconds),
        "invalid_clock_records": invalid_clocks, "severity_counts": dict(severity_counts),
        "suppliers": dict(by_supplier), "daily_incidents": dict(sorted(timeline.items())),
        "communications_sent": len(sent), "auto_sent": auto_sent,
        "communication_sla_percent": _percent(sum(bool(mail.sla_met) for mail in sent), len(sent)),
        "communications_overdue": overdue,
        "remediations": corrective.count(), "remediations_complete": corrective.filter(state="done").count(),
        "remediations_overdue": corrective.exclude(state="done").filter(due_date__lt=end.date()).count(),
        "final_rcas": final_rcas, "recurrences": sum(n - 1 for n in recurrence.values() if n > 1),
        "source_counts": dict(Counter(row.source for row in incident_cohort)),
        "service_counts": dict(Counter(row.service or "Unassigned" for row in incident_cohort)),
        "customer_counts": dict(Counter(row.customer or "Unassigned" for row in incident_cohort)),
        "inconclusive": outcomes["monitoring"],
        "communication_auto_send_percent": _percent(auto_sent, len(sent)),
        "records": _records(assessment_cohort, incident_cohort),
        "bridge_cases": scope.filter(pk__in=incident_pks, history__kind="bridge_opened").distinct().count(),
        "include_examples": include_examples,
        "answers": _answers(list(scope.filter(created_at__gte=start, created_at__lte=end))),
    }
