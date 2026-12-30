"""Escalation correctness (ADR-050 as amended 2026-11-28): less software, more conversation.

Timing is a fact, so it's computed here from Transition timestamps and never stored or debated:
`on_time`, `late` (a person escalated after LATE_RATIO of the tier's limit) or `unattended` (the
clock or unanswered nudges escalated it). Judgment is a conversation: a person and an AI assistant
read the record over MCP, guided by the stored prompt (prompts/grade_escalations.md), and record the
grades they agree on as append-only `EscalationGrade` rows. Reports show per-tier rates only.
"""
import uuid
from collections import Counter
from pathlib import Path

from . import answers, handoff_ai, permissions, timers
from .assessments import append
from .models import Case, EscalationGrade, OperatingModeWindow, Status

LATE_RATIO = 0.8
PROMPT_PATH = Path(__file__).parent / "prompts" / "grade_escalations.md"
JUDGMENT = {"escalation": {"warranted", "premature", "undetermined"},
            "triage": {"correct", "missed", "undetermined"},
            "answer": {"correct", "missed", "undetermined"}}  # ADR-085: one grade per part of the first answer


def prompt() -> str:
    return PROMPT_PATH.read_text()


def _mode_at(moment) -> str:
    window = OperatingModeWindow.objects.filter(mode="race", started_at__lte=moment).order_by("-started_at").first()
    return "race" if window and (window.ended_at is None or window.ended_at > moment) else "highway"


def _who(actor: str) -> str:
    if actor in ("system:auto-escalation", "system:deadline"):
        return "clock"
    if actor == "system:nudge":
        return "unanswered nudges"
    return "system" if actor.startswith("system") else "person"


def _exits(case):
    """Each time the case left a tier (escalated or resolved), with how long it held the tier."""
    entered, tier, acked = case.promoted_at or case.created_at, None, False
    for t in case.transitions.order_by("at", "id"):
        if tier is None:
            tier = t.from_tier
        if t.from_tier == t.to_tier and t.to_status == Status.OPEN:
            acked = True  # a same-tier transition while open is the acknowledgement (ADR-007)
            continue
        yield t, tier, entered, acked
        entered, tier, acked = t.at, t.to_tier, False


def _timing(who, kind, seconds, limit):
    if kind == "escalation" and who in ("clock", "unanswered nudges"):
        return "unattended"
    if kind == "escalation" and limit and seconds > LATE_RATIO * limit:
        return "late"
    return "on_time"


def _latest_grades(case) -> dict:
    """The latest grade of each subject: a later grade supersedes (append-only, ADR-050 §2)."""
    return {(g.subject, g.part if g.subject == "answer" else g.transition_id or str(g.triage_id)): g
            for g in case.escalation_grades.all()}


def _grade_dict(grade):
    if grade is None:
        return None
    return {"grade": grade.grade, "justification": grade.justification,
            "by": grade.graded_by.username if grade.graded_by else None}


def _exit_row(t, tier, entered, acked, grade) -> dict:
    kind = "resolution" if t.to_status == Status.RESOLVED else "escalation"
    mode = _mode_at(entered)
    limit = timers.seconds(f"tier_sla_{tier.lower()}", mode=mode)
    seconds = round((t.at - entered).total_seconds())
    who = _who(t.actor)
    return {"id": t.id, "kind": kind, "from_tier": tier, "to_tier": t.to_tier, "at": t.at.isoformat(),
            "by": who, "actor": t.actor, "reason": t.reason, "seconds_in_tier": seconds,
            "tier_limit_seconds": limit, "mode": mode, "acknowledged_in_tier": acked,
            "timing": _timing(who, kind, seconds, limit),
            "needs_judgment": kind == "escalation" and who == "person", "grade": _grade_dict(grade)}


def _triage_row(d, grade) -> dict:
    return {"id": str(d.id), "actor": d.actor, "verdict": d.verdict, "responsibility": d.responsibility,
            "confidence": d.confidence, "rationale": d.rationale, "grade": _grade_dict(grade)}


def first_answer(case: Case) -> dict:
    """The answer as it was when first complete (the one graded), from its history entry."""
    event = case.history.filter(kind="answered").order_by("pk").first()
    return {part: (event.data.get(part) or "") for part in answers.PARTS} if event else {}


def _answer_row(case, latest) -> dict | None:
    if not case.answered_at:
        return None
    given = first_answer(case)
    return {"given": given, "now": answers.parts(case), "answered_at": case.answered_at.isoformat(),
            "answered_by": case.answered_by, **answers.measures(case),
            "grades": {part: _grade_dict(latest.get(("answer", part))) for part in answers.PARTS if given.get(part)}}


def record(case: Case) -> dict:
    """Everything a grading conversation needs, with timing already measured."""
    latest = _latest_grades(case)
    resolve = case.transitions.filter(to_status=Status.RESOLVED).order_by("-at").first()
    exits = [_exit_row(t, tier, entered, acked, latest.get(("escalation", t.id)))
             for t, tier, entered, acked in _exits(case)]
    triage = [_triage_row(d, latest.get(("triage", str(d.id)))) for d in case.triage_decisions.order_by("created_at")]
    return {"case": case.number, "title": case.title, "stage": case.stage, "outcome": case.outcome,
            "resolved_at": case.resolved_at.isoformat() if case.resolved_at else None,
            "fixed_at_tier": resolve.from_tier if resolve else None,
            "resolve_reason": resolve.reason if resolve else "",
            "tier_roles": handoff_ai.TIER_ROLES, "exits": exits, "triage_decisions": triage,
            "answer": _answer_row(case, latest)}


def _answer_target(case, part) -> dict:
    given = first_answer(case)
    if not given:
        raise ValueError("This case has no answer to grade yet.")
    if part not in answers.PARTS:
        raise ValueError(f"Grade one part of the answer: {', '.join(answers.PARTS)}.")
    if not given[part]:
        raise ValueError(f"The answer didn't include {part} (impact none needs no owner or kind).")
    return {"part": part}


def _target(case, subject, subject_id) -> dict:
    """The graded thing: a person's escalation (a Transition), a triage decision, or one part of the answer."""
    if subject == "answer":
        return _answer_target(case, subject_id)
    if subject == "escalation":
        transition = case.transitions.filter(pk=subject_id).first() if str(subject_id).isdigit() else None
        if transition is None or transition.from_tier == transition.to_tier or transition.to_status != Status.OPEN:
            raise ValueError("No escalation with that id on this case.")
        if _who(transition.actor) != "person":
            raise ValueError("Only a person's escalation is graded on judgment; this one was the clock's.")
        return {"transition": transition}
    decision = case.triage_decisions.filter(pk=subject_id).first() if _uuid(subject_id) else None
    if decision is None:
        raise ValueError("No triage decision with that id on this case.")
    return {"triage": decision}


def _check(case, user, subject, grade, justification) -> None:
    if permissions.user_tier_rank(user) < 1:
        raise PermissionError("Grading needs T2 or T3.")
    if subject not in JUDGMENT:
        raise ValueError("The subject is escalation, triage or answer.")
    if subject == "answer" and case.stage not in ("review", "closed"):
        raise ValueError("Grade the answer once the case is closed or in review.")
    if subject != "answer" and not case.resolved_at:
        raise ValueError("Grade once the incident is resolved.")
    if grade not in JUDGMENT[subject]:
        raise ValueError(f"Grade a {subject} as one of: {', '.join(sorted(JUDGMENT[subject]))}.")
    if not justification.strip():
        raise ValueError("Give a one-line justification.")


def record_grade(case: Case, *, user, subject: str, subject_id, grade: str, justification: str,
                 assisted_by: str = "") -> EscalationGrade:
    """Record an agreed judgment grade. T2 or T3; escalations and triage once resolved, the answer once
    the case is closed or in review."""
    _check(case, user, subject, grade, justification)
    row = EscalationGrade.objects.create(case=case, subject=subject, grade=grade, justification=justification.strip(),
                                         graded_by=user, assisted_by=assisted_by.strip()[:128],
                                         **_target(case, subject, subject_id))
    what = f"Answer's {row.part.replace('_', ' ')}" if row.part else subject.capitalize()
    append(case, "escalation_graded", f"{what} graded {grade}: {row.justification}", user.username,
           {"grade_id": str(row.id), "subject": subject, "part": row.part, "grade": grade, "assisted_by": row.assisted_by})
    if subject == "triage":
        from . import autonomy  # lazy: autonomy reaches triage, which reaches services
        autonomy.on_grade(row)  # ADR-076: a costly miss or a slip narrows the entry at once
    return row


def _uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def _tally(case, judgment, timing, triage):
    latest = _latest_grades(case)
    for exit_ in record(case)["exits"]:
        if exit_["kind"] != "escalation":
            continue
        timing.setdefault(exit_["from_tier"], Counter())[exit_["timing"]] += 1
        if grade := latest.get(("escalation", exit_["id"])):
            judgment.setdefault(exit_["from_tier"], Counter())[grade.grade] += 1
    triage.update(g.grade for (subject, _), g in latest.items() if subject == "triage")


def rates(cases) -> dict:
    """Per-tier rates only (ADR-050 §4): no per-person view. Judgment from the latest grade of each
    escalation; timing measured for every escalation; the assistant's triage alongside."""
    judgment, timing, triage = {}, {}, Counter()
    for case in cases:
        _tally(case, judgment, timing, triage)
    return {"judgment": {t: dict(c) for t, c in sorted(judgment.items())},
            "timing": {t: dict(c) for t, c in sorted(timing.items())}, "triage": dict(triage)}
