"""The answer and its measures (ADR-085, F-090).

An answer is three things about a case: whose problem it is (`responsibility`: ours, a supplier's or the
client's), how many it touches (`impact`: low, moderate or high, on the scale in settings.IMPACT_SCALE) and
what kind it is (`fault_domain`: software or environment). Impact "none" is an answer on its own: nothing
is wrong, so there is nobody to route it to.

Three measures, always reported side by side and never blended:
- time to answer: from the case opening until the answer was first complete (`answered_at`, never moved);
- answer quality: each part graded afterwards in the review (grading, subject "answer");
- time to act: from the answer until the first action that put it in front of the right people.

`answered_at` doesn't move when a part changes later: the first answer is the one graded, so answering
fast and wrong shows as a quality miss, not as speed.
"""
from django.db import transaction
from django.utils import timezone

from .assessments import append
from .models import Case, FaultDomain, Responsibility

PARTS = ("responsibility", "impact", "fault_domain")
IMPACTS = ("none", "low", "moderate", "high")
# History kinds that put a case in front of people: a page, a sent communication, a specialist engaged.
# F-091's routing actions add theirs here.
ACT_KINDS = ("tier_paged", "communication_sent", "communication_auto_sent", "sme_paged", "bug_opened")


def complete(case: Case) -> bool:
    if case.impact == "none":
        return True
    return case.impact in IMPACTS and bool(case.responsibility) and bool(case.fault_domain)


def parts(case: Case) -> dict:
    return {"responsibility": case.responsibility, "impact": case.impact, "fault_domain": case.fault_domain}


def validate(responsibility: str = "", impact: str = "", fault_domain: str = "") -> None:
    if responsibility and responsibility not in Responsibility.values:
        raise ValueError(f"responsibility is one of: {', '.join(Responsibility.values)}")
    if impact and impact not in IMPACTS + ("unknown",):
        raise ValueError(f"impact is one of: {', '.join(IMPACTS)}")
    if fault_domain and fault_domain not in FaultDomain.values:
        raise ValueError(f"fault_domain is one of: {', '.join(FaultDomain.values)}")


def note_if_answered(case: Case, actor: str) -> bool:
    """Stamp the answer the first time it is complete. Call after any part changes, inside the change's
    transaction. Returns True when this call stamped it."""
    if case.answered_at or not complete(case):
        return False
    now = timezone.now()
    updated = Case.objects.filter(pk=case.pk, answered_at__isnull=True).update(answered_at=now, answered_by=actor[:128])
    if not updated:
        return False
    case.answered_at, case.answered_by = now, actor[:128]
    seconds = round((now - case.created_at).total_seconds())
    append(case, "answered", f"Answered in {_duration(seconds)}: {summary(case)}.", actor,
           {**parts(case), "seconds_to_answer": seconds})
    return True


def after_change(case: Case, actor: str) -> None:
    """Call after any part changes: note the answer if it's now complete, and route by it (ADR-086)."""
    note_if_answered(case, actor)
    if case.answered_at:
        from . import routes  # routes reads the answer; the answer triggers routes
        routes.plan(case, actor)


def record(case: Case, *, actor: str, reason: str, responsibility: str = "", impact: str = "",
           fault_domain: str = "") -> Case:
    """Set the parts given (blank leaves a part as it is) and note the answer if it's now complete."""
    validate(responsibility, impact, fault_domain)
    if not (responsibility or impact or fault_domain):
        raise ValueError("Give at least one of responsibility, impact or fault_domain.")
    if not reason.strip():
        raise ValueError("Give a reason.")
    with transaction.atomic():
        row = Case.objects.select_for_update().get(pk=case.pk)
        given = {"responsibility": responsibility, "impact": impact, "fault_domain": fault_domain}
        for part, value in given.items():
            if value:
                setattr(row, part, value)
        row.save(update_fields=[p for p, v in given.items() if v] + ["updated_at"])
        append(row, "answer_set", reason.strip(), actor, {p: v for p, v in given.items() if v})
        after_change(row, actor)
    return row


def from_triage(case: Case, *, verdict: str, responsibility: str, fault_domain: str, actor: str) -> None:
    """Triage's classification fills parts nobody has set: a real verdict gives whose problem and what
    kind; a false positive says impact is none. An undetermined verdict answers nothing."""
    fields = []
    if verdict == "real":
        for part, value in (("responsibility", responsibility), ("fault_domain", fault_domain)):
            if not getattr(case, part) and value:
                setattr(case, part, value)
                fields.append(part)
    elif verdict == "false_positive" and case.impact == "unknown":
        case.impact = "none"
        fields.append("impact")
    if fields:
        case.save(update_fields=fields + ["updated_at"])
        after_change(case, actor)


def summary(case: Case) -> str:
    if case.impact == "none":
        return "no impact"
    who = {"internal": "ours", "vendor": "a supplier's", "client": "the client's"}.get(case.responsibility, "?")
    return f"{who}, {case.impact} impact, {case.fault_domain or '?'}"


def acted_at(case: Case):
    """The first time the case was put in front of people (a page that went out, a sent communication,
    a specialist engaged), or None."""
    for event in case.history.filter(kind__in=ACT_KINDS).order_by("occurred_at", "pk"):
        if event.kind == "tier_paged" and event.data.get("ok") is False:
            continue
        return event.occurred_at
    return None


def measures(case: Case) -> dict:
    """The case's own three measures: seconds to answer, seconds to act (from the answer; an action taken
    before the answer counts as zero), and nothing for an impact-none answer, which needs no action."""
    if not case.answered_at:
        return {"seconds_to_answer": None, "seconds_to_act": None}
    to_answer = round((case.answered_at - case.created_at).total_seconds())
    acted = acted_at(case) if case.impact != "none" else None
    to_act = max(0, round((acted - case.answered_at).total_seconds())) if acted else None
    return {"seconds_to_answer": to_answer, "seconds_to_act": to_act}


def _duration(seconds: int) -> str:
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{round(seconds / 60)} min"
    return f"{round(seconds / 3600, 1)} h"
