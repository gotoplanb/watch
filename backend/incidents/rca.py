"""The review stage of a case: the RCA, section by section (#79, ADR-071).

The RCA is a fixed set of sections, each with its own state: empty → ai_draft → drafted →
changes_requested → approved. Anyone at T2 or T3 works it (edit, comment, curate evidence, apply AI
drafts, send it to T3); in practice the T2 does most of it. Only T3 approves a section, requests
changes, or finalizes, and finalize needs every section approved and the incident resolved; it closes
the case. Bulk apply/approve answer a whole conversation turn ("approve everything that's ready") and
say what they skipped and why. Every step is a case-history entry.

The partner (external) export needs the RCA final and legal clearance recorded. Every export is
recorded in the history.
"""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import assessments, events, permissions, rca_ai, timers
from .models import CaseStage, RcaComment, RcaProjection, RcaSection, RcaSectionState

SECTIONS = rca_ai.SECTIONS
LABELS = dict(SECTIONS)
KEYS = [key for key, _ in SECTIONS]
# Shared with the partner, in plain language: no names, internal links, escalation audit or five whys.
EXTERNAL_SECTIONS = ["summary", "impact", "timeline", "root_cause", "corrective_actions"]
S = RcaSectionState


class RcaBlocked(ValueError):
    """A step that can't happen yet; `blocking` names the sections in the way."""

    def __init__(self, message, blocking=()):
        super().__init__(message)
        self.blocking = list(blocking)


def _rank(user):
    return permissions.user_tier_rank(user)


def _require_worker(user, case):
    if not case.promoted_at:
        raise ValueError("A case gets an RCA once it has been an incident.")
    if _rank(user) < 1:
        raise PermissionError("Working the RCA needs T2 or T3.")


def _require_t3(user, what):
    if _rank(user) < 2:
        raise PermissionError(f"Only T3 can {what}.")


def ensure(case) -> RcaProjection:
    """The case's RCA, with a row for every section."""
    projection, _ = RcaProjection.objects.get_or_create(case=case)
    have = set(projection.sections.values_list("key", flat=True))
    RcaSection.objects.bulk_create([RcaSection(projection=projection, key=key) for key in KEYS if key not in have])
    return projection


def _locked(projection):
    if projection.state == "final":
        raise ValueError("The RCA is final.")


def _section(projection, key) -> RcaSection:
    if key not in LABELS:
        raise ValueError(f"Unknown section {key!r}; sections: {', '.join(KEYS)}.")
    return projection.sections.select_for_update().get(key=key)


def _keys(keys) -> list:
    if keys in ("all", None, ["all"]):
        return list(KEYS)
    keys = [keys] if isinstance(keys, str) else list(keys)
    unknown = [k for k in keys if k not in LABELS]
    if unknown:
        raise ValueError(f"Unknown section(s) {', '.join(unknown)}; sections: {', '.join(KEYS)}.")
    return keys


def _log(case, kind, body, user, data=None):
    assessments.append(case, kind, body, user.username if user else "system", data or {})


@transaction.atomic
def edit(case, key, *, user, body):
    """Write a section. An approved section that changes goes back to drafted (T3 re-approves)."""
    _require_worker(user, case)
    projection = ensure(case)
    _locked(projection)
    section = _section(projection, key)
    section.body = body.strip()
    section.state = S.DRAFTED if section.body else S.EMPTY
    section.approved_by, section.approved_at, section.updated_by = None, None, user
    section.save()
    _log(case, "rca_section_edited", f"RCA {LABELS[key]} {'written' if section.body else 'cleared'}.", user,
         {"section": key})
    return section


def draft(case, *, user):
    """Ask the AI for a draft of every section still empty or holding an unapplied draft. Drafts
    wait as `ai_draft` ("check it") until a person applies them. Raises rca_ai.DraftError."""
    from . import services
    _require_worker(user, case)
    projection = ensure(case)
    _locked(projection)
    result = rca_ai.draft(services.rca_markdown(case))  # the model call stays outside the lock
    drafts = rca_ai.split_sections(result.text)
    with transaction.atomic():
        filled = []
        for section in projection.sections.select_for_update().filter(key__in=list(drafts),
                                                                     state__in=[S.EMPTY, S.AI_DRAFT]):
            section.ai_draft, section.ai_provider = drafts[section.key], f"{result.provider}:{result.model}"
            section.state = S.AI_DRAFT
            section.save(update_fields=["ai_draft", "ai_provider", "state", "updated_at"])
            filled.append(section.key)
        _log(case, "rca_ai_drafted", f"AI drafted {len(filled)} RCA section(s) via {result.provider} ({result.model}).",
             user, {"sections": filled, "provider": result.provider, "model": result.model})
    return filled


@transaction.atomic
def apply(case, keys="all", *, user) -> dict:
    """Accept AI drafts as the sections' text. Returns what was applied and what was skipped, and why."""
    _require_worker(user, case)
    projection = ensure(case)
    _locked(projection)
    applied, skipped = [], []
    for key in _keys(keys):
        section = _section(projection, key)
        if section.state != S.AI_DRAFT:
            skipped.append({"section": key, "reason": "no AI draft waiting"})
            continue
        section.body, section.ai_draft, section.state, section.updated_by = section.ai_draft, "", S.DRAFTED, user
        section.save()
        applied.append(key)
    if applied:
        _log(case, "rca_drafts_applied", f"Applied AI drafts: {', '.join(LABELS[k] for k in applied)}.", user,
             {"sections": applied})
    return {"applied": applied, "skipped": skipped}


@transaction.atomic
def comment(case, key, *, user, body):
    _require_worker(user, case)
    if not body.strip():
        raise ValueError("Write the comment first.")
    projection = ensure(case)
    section = _section(projection, key)
    note = RcaComment.objects.create(section=section, author=user, body=body.strip())
    _log(case, "rca_comment", f"On {LABELS[key]}: {body.strip()}", user, {"section": key})
    return note


@transaction.atomic
def approve(case, keys="all", *, user) -> dict:
    """T3 approves drafted sections. Returns what was approved and what was skipped, and why."""
    _require_t3(user, "approve RCA sections")
    _require_worker(user, case)
    projection = ensure(case)
    _locked(projection)
    reasons = {S.EMPTY: "nothing written yet", S.AI_DRAFT: "AI draft not applied yet (apply it first)",
               S.CHANGES_REQUESTED: "changes requested; edit it first", S.APPROVED: "already approved"}
    approved, skipped = [], []
    for key in _keys(keys):
        section = _section(projection, key)
        if section.state != S.DRAFTED:
            skipped.append({"section": key, "reason": reasons[section.state]})
            continue
        section.state, section.approved_by, section.approved_at = S.APPROVED, user, timezone.now()
        section.save()
        approved.append(key)
    if approved:
        _log(case, "rca_sections_approved", f"T3 approved: {', '.join(LABELS[k] for k in approved)}.", user,
             {"sections": approved})
    return {"approved": approved, "skipped": skipped}


@transaction.atomic
def request_changes(case, key, *, user, body):
    _require_t3(user, "request changes")
    _require_worker(user, case)
    if not body.strip():
        raise ValueError("Say what needs to change.")
    projection = ensure(case)
    _locked(projection)
    section = _section(projection, key)
    if section.state == S.EMPTY:
        raise ValueError("Nothing is written in that section yet.")
    section.state, section.approved_by, section.approved_at = S.CHANGES_REQUESTED, None, None
    section.save()
    RcaComment.objects.create(section=section, author=user, body=body.strip(), kind="changes_requested")
    _log(case, "rca_changes_requested", f"T3 requested changes to {LABELS[key]}: {body.strip()}", user,
         {"section": key})
    return section


@transaction.atomic
def send_to_t3(case, *, user):
    _require_worker(user, case)
    projection = ensure(case)
    _locked(projection)
    projection.state, projection.sent_to_t3_at = "review", timezone.now()
    projection.save(update_fields=["state", "sent_to_t3_at", "updated_at"])
    _log(case, "rca_sent_to_t3", "RCA sent to T3 for review.", user)
    return projection


@transaction.atomic
def finalize(case, *, user):
    """T3 makes the RCA final once every section is approved and the incident is resolved. The case
    closes (ADR-069)."""
    _require_t3(user, "finalize the RCA")
    _require_worker(user, case)
    projection = ensure(case)
    _locked(projection)
    if not case.resolved_at:
        raise RcaBlocked("Resolve the incident before finalizing its RCA.")
    blocking = list(projection.sections.exclude(state=S.APPROVED).values_list("key", flat=True))
    if blocking:
        raise RcaBlocked(f"Not approved yet: {', '.join(LABELS[k] for k in blocking)}.", blocking)
    now = timezone.now()
    projection.state, projection.finalized_at, projection.finalized_by = "final", now, user
    projection.save(update_fields=["state", "finalized_at", "finalized_by", "updated_at"])
    if case.stage == CaseStage.REVIEW:
        case.stage, case.closed_at = CaseStage.CLOSED, now
        case.save(update_fields=["stage", "closed_at", "updated_at"])
        events.emit("case.closed", {"case_id": str(case.pk), "outcome": case.outcome, "actor": user.username})
    _log(case, "rca_finalized", "T3 finalized the RCA; the case is closed.", user)
    return projection


@transaction.atomic
def clear_legal(case, *, user, note):
    """Record that legal cleared the partner version (T3 or an admin), required for external export."""
    if not (_rank(user) >= 2 or user.is_staff):
        raise PermissionError("Only T3 or an admin can record legal clearance.")
    projection = ensure(case)
    if projection.state != "final":
        raise ValueError("Finalize the RCA before legal clearance.")
    if not note.strip():
        raise ValueError("Record who in legal cleared it, or how.")
    projection.legal_cleared_at, projection.legal_cleared_by, projection.legal_note = timezone.now(), user, note.strip()
    projection.save(update_fields=["legal_cleared_at", "legal_cleared_by", "legal_note", "updated_at"])
    _log(case, "rca_legal_cleared", f"Legal clearance recorded: {note.strip()}", user)
    return projection


def _due(case):
    if not case.resolved_at:
        return None, None
    return (case.resolved_at + timedelta(seconds=timers.seconds("rca_to_t3")),
            case.resolved_at + timedelta(seconds=timers.seconds("external_rca")))


def state(case) -> dict:
    """The RCA as it stands, for the API, MCP and `wt`: every section with its state, text, AI draft
    and comments, plus what blocks finalizing and the review deadlines."""
    from . import operations
    projection = ensure(case)
    sections = list(projection.sections.select_related("approved_by").prefetch_related("comments__author"))
    order = {key: i for i, key in enumerate(KEYS)}
    sections.sort(key=lambda s: order.get(s.key, 99))
    to_t3, external = _due(case)
    blocking = [s.key for s in sections if s.state != S.APPROVED]
    return {
        "case": case.number, "state": projection.state,
        "sent_to_t3_at": _iso(projection.sent_to_t3_at),
        "finalized_at": _iso(projection.finalized_at),
        "finalized_by": projection.finalized_by.username if projection.finalized_by else None,
        "legal_cleared_at": _iso(projection.legal_cleared_at), "legal_note": projection.legal_note,
        "due": {"rca_to_t3": _iso(to_t3), "external_rca": _iso(external)},
        "sections": [{"key": s.key, "label": LABELS.get(s.key, s.key), "state": s.state, "body": s.body,
                      "ai_draft": s.ai_draft, "ai_provider": s.ai_provider,
                      "approved_by": s.approved_by.username if s.approved_by else None,
                      "comments": [{"kind": c.kind, "author": c.author.username if c.author else None,
                                    "body": c.body, "at": _iso(c.at)} for c in s.comments.all()]}
                     for s in sections],
        "finalize_blocked_by": ([] if case.resolved_at else ["the incident isn't resolved"]) + blocking,
        "selections": [{"event": sel.event_id, "section": sel.section, "note": sel.note}
                       for sel in projection.selections.order_by("event__occurred_at")],
        "markdown": operations.rca_markdown(case),
    }


def _iso(value):
    return value.isoformat() if value else None


def export(case, version, *, user) -> tuple[str, bytes]:
    """The RCA as a PDF: `internal` (everything) or `external` (the partner version, which needs the
    RCA final and legally cleared). Recorded in the history. Returns (filename, pdf bytes)."""
    if version not in ("internal", "external"):
        raise ValueError("Choose internal or external.")
    _require_worker(user, case)
    projection = ensure(case)
    if version == "external" and not (projection.state == "final" and projection.legal_cleared_at):
        raise RcaBlocked("The partner version needs the RCA final and legal clearance recorded.")
    from . import rca_pdf
    pdf = rca_pdf.render(case, projection, external=version == "external")
    _log(case, "rca_exported", f"Exported the {version} RCA as PDF.", user, {"version": version})
    return f"{case.number}-rca-{version}.pdf", pdf
