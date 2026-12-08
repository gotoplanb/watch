"""
The triage assistant earns autonomy from its grades, and loses it faster (ADR-076).

The unit is one matrix entry: verdict × cell × mode, where the cell is the entry's key
(`internal/software`, or `*` for a verdict that has one entry). Only AI decisions count (provider
not `matrix`), grouped by fingerprint (provider, model, prompt hash), with each decision's latest
triage grade (ADR-050). `undetermined` grades say nothing either way and aren't counted.

- Widening is PROPOSED, never applied: an entry that takes no action, with at least MIN_GRADED
  graded AI decisions in WINDOW_DAYS at BAR or better, no costly miss, and the ADR-075 eval baseline
  on the same model and prompt. A person enacts it as a matrix PR.
- Narrowing APPLIES AT ONCE: a costly miss (the assistant acted and the decision was graded missed),
  or an acting entry falling below BAR over at least MIN_GRADED, writes an AutonomyOverride and
  `triage.run_triage` disposes AI decisions there as no_action until a T3 clears it.
"""
from collections import defaultdict
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import permissions, routing_matrix, triage_eval
from .models import AutonomyOverride, EscalationGrade, TriageDecision, TriageDisposition

WINDOW_DAYS = 30
MIN_GRADED = 20
BAR = 0.95
MATRIX = "matrix"


def is_ai(decision) -> bool:
    return decision.actor == TriageDecision.ASSISTANT_ACTOR and decision.provider not in ("", MATRIX)


def entry(decision) -> tuple[str, str, str]:
    """(verdict, cell, mode): the matrix entry that disposed this decision."""
    cell = routing_matrix.entry_key(decision.responsibility, decision.fault_domain, decision.verdict)
    return decision.verdict, cell, decision.mode


def active_override(verdict: str, cell: str, mode: str):
    return AutonomyOverride.objects.filter(verdict=verdict, cell=cell, mode=mode, cleared_at__isnull=True).first()


def _matrix_action(verdict, cell, mode) -> str:
    return routing_matrix.matrix()["disposition"][verdict][cell][mode]


def _latest_grades(since) -> dict:
    """{decision id: its latest triage grade}, for AI decisions made since `since`."""
    latest = {}
    grades = (EscalationGrade.objects.filter(subject="triage", triage__created_at__gte=since)
              .select_related("triage").order_by("created_at", "id"))
    for grade in grades:
        if is_ai(grade.triage):
            latest[grade.triage_id] = grade
    return latest


def _tally(grades) -> dict:
    """Per (entry, fingerprint): graded (correct + missed), correct, costly misses."""
    rows = defaultdict(lambda: {"graded": 0, "correct": 0, "costly_misses": 0})
    for grade in grades:
        if grade.grade == "undetermined":
            continue
        d = grade.triage
        row = rows[(entry(d), (d.provider, d.model, d.prompt_sha256))]
        row["graded"] += 1
        row["correct"] += grade.grade == "correct"
        row["costly_misses"] += grade.grade == "missed" and d.disposition != TriageDisposition.NO_ACTION
    return rows


def _eval_ok(fingerprint) -> bool:
    """The ADR-075 baseline was measured on this model and prompt (the gate's own fingerprint)."""
    baseline = triage_eval.load_baseline()
    _, model, prompt = fingerprint
    return bool(baseline) and baseline["model"] == model and baseline["prompt_sha256"] == prompt


def _cell_row(key, fingerprint, row) -> dict:
    (verdict, cell, mode) = key
    override = active_override(verdict, cell, mode)
    matrix_action = _matrix_action(verdict, cell, mode)
    accuracy = round(row["correct"] / row["graded"], 4) if row["graded"] else None
    return {"verdict": verdict, "cell": cell, "mode": mode, "matrix_action": matrix_action,
            "effective_action": TriageDisposition.NO_ACTION if override else matrix_action,
            "override": str(override.id) if override else None,
            "provider": fingerprint[0], "model": fingerprint[1], "prompt_sha256": fingerprint[2][:12],
            "eval_baseline": _eval_ok(fingerprint), **row, "accuracy": accuracy}


def _widening(row) -> dict | None:
    if row["effective_action"] != TriageDisposition.NO_ACTION or row["override"]:
        return None
    targets = sorted(routing_matrix.actions_for(row["verdict"]) - {TriageDisposition.NO_ACTION})
    earned = (row["graded"] >= MIN_GRADED and row["accuracy"] >= BAR and not row["costly_misses"]
              and row["eval_baseline"])
    if not (earned and targets):
        return None
    return {"kind": "widen", "verdict": row["verdict"], "cell": row["cell"], "mode": row["mode"],
            "to": targets, "model": row["model"],
            "why": f"{row['correct']}/{row['graded']} graded correct in {WINDOW_DAYS} days, no costly miss, "
                   f"eval baseline on this model and prompt. Enact as a PR to triage-matrix.yaml."}


def status(now=None) -> dict:
    """Every graded entry's record, the widening proposals, and the active overrides (with the
    narrowing each one proposes making permanent)."""
    now = now or timezone.now()
    rows = [_cell_row(key, fp, row) for (key, fp), row in
            sorted(_tally(_latest_grades(now - timedelta(days=WINDOW_DAYS)).values()).items())]
    overrides = [_override_dict(o) for o in AutonomyOverride.objects.filter(cleared_at__isnull=True)]
    proposals = [p for p in (_widening(r) for r in rows) if p]
    proposals += [{"kind": "narrow", "verdict": o["verdict"], "cell": o["cell"], "mode": o["mode"], "to": ["no_action"],
                   "why": f"Narrowed automatically: {o['reason']} Make it permanent with a PR to triage-matrix.yaml, "
                          f"or clear the override."} for o in overrides]
    return {"window_days": WINDOW_DAYS, "min_graded": MIN_GRADED, "bar": BAR,
            "cells": rows, "proposals": proposals, "overrides": overrides}


def _override_dict(o) -> dict:
    return {"id": str(o.id), "verdict": o.verdict, "cell": o.cell, "mode": o.mode, "matrix_action": o.matrix_action,
            "reason": o.reason, "case": o.case.number if o.case else None, "created_at": o.created_at.isoformat(),
            "cleared_at": o.cleared_at.isoformat() if o.cleared_at else None,
            "cleared_by": o.cleared_by.username if o.cleared_by else None, "clear_reason": o.clear_reason}


def _slipped(verdict, cell, mode, fingerprint, now) -> dict | None:
    row = _tally(_latest_grades(now - timedelta(days=WINDOW_DAYS)).values()).get(((verdict, cell, mode), fingerprint))
    if row and row["graded"] >= MIN_GRADED and row["correct"] / row["graded"] < BAR:
        return row
    return None


@transaction.atomic
def on_grade(grade, now=None):
    """Called when a triage grade is recorded: narrow the entry at once on a costly miss or a slip.
    Returns the new override, or None."""
    from .assessments import append
    decision = grade.triage
    if decision is None or not is_ai(decision):
        return None
    verdict, cell, mode = entry(decision)
    matrix_action = _matrix_action(verdict, cell, mode)
    if matrix_action == TriageDisposition.NO_ACTION or active_override(verdict, cell, mode):
        return None
    now = now or timezone.now()
    if grade.grade == "missed" and decision.disposition != TriageDisposition.NO_ACTION:
        reason = (f"Costly miss on {decision.case.number}: the assistant did {decision.disposition} and the "
                  f"decision was graded missed ({grade.justification}).")
    elif row := _slipped(verdict, cell, mode, (decision.provider, decision.model, decision.prompt_sha256), now):
        reason = f"Slipped below {BAR:.0%}: {row['correct']}/{row['graded']} graded correct in {WINDOW_DAYS} days."
    else:
        return None
    override = AutonomyOverride.objects.create(verdict=verdict, cell=cell, mode=mode, matrix_action=matrix_action,
                                               reason=reason, case=decision.case, grade=grade)
    append(decision.case, "autonomy_narrowed",
           f"Triage autonomy narrowed ({verdict} · {cell} · {mode}): {matrix_action} → no_action. {reason}",
           "system:autonomy", {"override_id": str(override.id), "verdict": verdict, "cell": cell, "mode": mode})
    return override


def clear(user, override_id, reason: str) -> AutonomyOverride:
    """A T3 hands the action back, with a reason (ADR-076 §5)."""
    if permissions.user_tier_rank(user) < 2:
        raise PermissionError("Clearing an autonomy override needs T3.")
    if not reason.strip():
        raise ValueError("Give a reason for clearing it.")
    override = AutonomyOverride.objects.filter(pk=override_id, cleared_at__isnull=True).first()
    if override is None:
        raise ValueError("No active override with that id.")
    override.cleared_at, override.cleared_by, override.clear_reason = timezone.now(), user, reason.strip()
    override.save(update_fields=["cleared_at", "cleared_by", "clear_reason"])
    return override
