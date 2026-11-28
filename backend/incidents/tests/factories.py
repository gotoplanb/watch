"""Test helpers for cases (ADR-069). `make_incident` stands in for what used to be
`incidents().create`: a case that is (or was) at the incident stage."""
import itertools

from django.utils import timezone

from incidents.models import AssessmentStatus, Case, CaseOutcome, CaseStage, Status

_seq = itertools.count(1)


def make_incident(*, status=Status.OPEN, **kw):
    """A case at the incident stage, or resolved (closed) when status=RESOLVED."""
    now = timezone.now()
    kw.setdefault("source", "test")
    kw.setdefault("title", "test incident")
    kw.setdefault("payload", {})
    kw.setdefault("dedupe_key", f"test-{next(_seq)}-{now.timestamp()}")
    kw.setdefault("assessment_status", AssessmentStatus.PROMOTED)
    kw.setdefault("promoted_at", now)
    if status == Status.RESOLVED:
        kw.setdefault("stage", CaseStage.CLOSED)
        kw.setdefault("outcome", CaseOutcome.RESOLVED)
        kw.setdefault("resolved_at", now)
        kw.setdefault("closed_at", now)
    else:
        kw.setdefault("stage", CaseStage.INCIDENT)
    return Case.objects.create(**kw)


def incidents():
    """Cases that reached the incident stage (what used to be the Incident table)."""
    return Case.objects.filter(promoted_at__isnull=False)
