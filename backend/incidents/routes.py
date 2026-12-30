"""Route by the answer (ADR-086, F-091).

The answer (ADR-085) decides what happens next:

  a supplier's, at or above the supplier's threshold (default moderate)  → tell the supplier
  ours, any impact                                                        → open a bug
  ours, moderate or high, still being assessed                            → page the on-call engineer
  the client's, at or above that client's threshold (default low)         → tell the client
  impact none, or no answer yet                                           → nothing

Every action starts as a draft (Dave, 2026-12-29): a person who is engaged can edit, send or cancel it,
and a timer from the catalog (`route_*`, possibly very short) does it when no one does, so nothing waits
on a human. Messages are handed straight to communications, whose own review window then runs; bugs and
pages are done from here by the operations sweep. A changed answer cancels drafts it no longer wants and
drafts what it now does. The whole thing is behind the `answer_routing` flag.
"""
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import flags, timers, tracker
from .assessments import append
from .models import Case, RouteAction, RouteContact

FLAG = "answer_routing"
ROUTER = "system:router"
RANK = {"low": 1, "moderate": 2, "high": 3}
DEFAULT_MIN = {"supplier": "moderate", "client": "low"}
TIMER = {"notify_supplier": "route_notify_supplier", "notify_client": "route_notify_client",
         "open_bug": "route_open_bug", "page_oncall": "route_page_oncall"}
CONTACT = {"notify_supplier": ("supplier", "supplier"), "notify_client": ("client", "customer")}
DECISIONS = ("send", "cancel", "edit")


class Stale(ValueError):
    pass


def enabled() -> bool:
    return flags.is_enabled(FLAG, default=False)


def contact(case: Case, kind: str) -> RouteContact | None:
    who, field = CONTACT[kind]
    name = getattr(case, field)
    return RouteContact.objects.filter(kind=who, name=name, active=True).first() if name else None


def _reaches(case: Case, kind: str) -> bool:
    found = contact(case, kind)
    floor = found.min_impact if found else DEFAULT_MIN[CONTACT[kind][0]]
    return RANK[case.impact] >= RANK[floor]


def wanted(case: Case) -> list[str]:
    """The actions the case's current answer routes to (pure: reads only the case and its contacts)."""
    if case.impact not in RANK or not case.answered_at:
        return []
    if case.responsibility == "vendor":
        return ["notify_supplier"] if _reaches(case, "notify_supplier") else []
    if case.responsibility == "client":
        return ["notify_client"] if _reaches(case, "notify_client") else []
    if case.responsibility == "internal":
        page = RANK[case.impact] >= RANK["moderate"] and not case.promoted_at
        return ["open_bug", *(["page_oncall"] if page else [])]
    return []


def plan(case: Case, actor: str) -> list[RouteAction]:
    """Bring the case's routes in line with its answer. Idempotent: an action already drafted or done
    isn't drafted again."""
    if not enabled():
        return []
    case.refresh_from_db()
    want = wanted(case)
    existing = {a.kind: a for a in case.routes.exclude(state="cancelled")}
    made = [_draft(case, kind) for kind in want if kind not in existing]
    for kind, action in existing.items():
        if kind not in want and action.state == "draft":
            _close(action, "cancelled", actor, "the answer changed")
    return made


def _answer_line(case: Case) -> str:
    from . import answers
    return answers.summary(case)


def _text(case: Case, kind: str) -> tuple[str, str]:
    link = f"{settings.WATCH_PUBLIC_BASE_URL.rstrip('/')}/ui/cases/{case.id}/"
    scale = settings.IMPACT_SCALE.get(case.impact, case.impact)
    facts = (f"Case: {case.number} · {case.title}\nAnswer: {_answer_line(case)} ({scale})\n"
             f"Service: {case.service or '—'} · customer: {case.customer or '—'} · supplier: {case.supplier or '—'}\n"
             f"{case.conclusion}\n\n{link}").rstrip()
    if kind == "notify_supplier":
        return (f"Active incident affecting us: {case.title}",
                f"We're seeing an active problem that our evidence points to your side.\n\n{facts}\n\n"
                "Please confirm you're investigating, and reply to this message with updates.")
    if kind == "notify_client":
        return (f"A problem on your side: {case.title}",
                f"Our evidence points to a problem in your app or integration, possibly a recent release.\n\n"
                f"{facts}\n\nReply to this message and we'll work it with you.")
    if kind == "open_bug":
        return f"[{case.number}] {case.title}", facts
    return f"Page the on-call engineer for {case.number}", f"Promote {case.number} to an incident and page T1.\n\n{facts}"


def _draft(case: Case, kind: str) -> RouteAction:
    summary, body = _text(case, kind)
    seconds = timers.seconds(TIMER[kind], policy=case.automation_policy)
    action = RouteAction.objects.create(case=case, kind=kind, summary=summary, body=body,
                                        deadline=timezone.now() + timedelta(seconds=seconds))
    label = action.get_kind_display()
    if kind in CONTACT:
        _hand_to_communications(action, seconds)
    else:
        append(case, "route_drafted", f"{label}: drafted; done in {seconds}s unless someone changes or cancels it.",
               ROUTER, {"route_id": str(action.id), "kind": kind, "deadline": action.deadline.isoformat()})
    return action


def _hand_to_communications(action: RouteAction, seconds: int) -> None:
    """A message route becomes a communication draft with the route's timer as its review window, so it
    is reviewed (edit, send now, don't send) like every other message."""
    from . import communications
    case = action.case
    found = contact(case, action.kind)
    who = CONTACT[action.kind][0]
    if found is None or not found.recipients():
        name = getattr(case, CONTACT[action.kind][1]) or "(none on the case)"
        _close(action, "skipped", ROUTER, f"no active {who} contact with recipients for {name}; tell them yourself or add one")
        return
    try:
        with transaction.atomic():
            row = communications.draft(case.pk, actor=ROUTER, subject=action.summary, body=action.body,
                                       recipients=found.recipients(), review_seconds=seconds, auto_send=True)
    except ValueError as exc:
        _close(action, "failed", ROUTER, str(exc))
        return
    action.ref = str(row.pk)
    _close(action, "done", ROUTER, f"drafted a message to {found.name}; it sends when its review window ends")


def _close(action: RouteAction, state: str, actor: str, note: str) -> None:
    action.state, action.decided_by, action.decided_at = state, actor[:128], timezone.now()
    if state in ("failed", "skipped"):
        action.error = note
    action.save(update_fields=["state", "decided_by", "decided_at", "error", "ref"])
    kind = {"done": "bug_opened" if action.kind == "open_bug" else "route_done",
            "cancelled": "route_cancelled", "failed": "route_failed", "skipped": "route_skipped"}[state]
    append(action.case, kind, f"{action.get_kind_display()}: {state} — {note}.", actor,
           {"route_id": str(action.id), "kind": action.kind, "state": state, "ref": action.ref})


def execute(action: RouteAction, actor: str) -> RouteAction:
    """Do a drafted bug or page now. The case is read fresh: the caller's copy may predate the answer."""
    case = Case.objects.get(pk=action.case_id)
    action.case = case
    if action.kind == "open_bug":
        try:
            action.ref = tracker.create_issue(action.summary, action.body, impact=case.impact,
                                              labels=["watch", case.number])
        except tracker.TrackerError as exc:
            _close(action, "failed", actor, str(exc))
            return action
        url = tracker.browse_url(action.ref)
        _close(action, "done", actor, f"opened {action.ref}" + (f" ({url})" if url else ""))
        return action
    from . import assessments
    try:
        with transaction.atomic():
            _, promoted = assessments.promote(case.pk, actor=actor, reason=action.summary,
                                              policy_reason=f"the answer routes to the on-call engineer: {_answer_line(case)}")
    except ValueError as exc:
        _close(action, "failed", actor, str(exc))
        return action
    _close(action, "done", actor, "promoted and T1 paged" if promoted else "already an incident; T1 was paged then")
    return action


def decide(case: Case, *, route_id, decision: str, actor: str, expected_version: int = 0,
           summary: str = "", body: str = "") -> RouteAction:
    """A person's say on a draft: send it now, cancel it, or edit its text (the timer keeps running)."""
    if decision not in DECISIONS:
        raise ValueError(f"decision is one of: {', '.join(DECISIONS)}")
    with transaction.atomic():
        action = RouteAction.objects.select_for_update().filter(case=case, pk=route_id).first()
        if action is None:
            raise ValueError("No route with that id on this case.")
        if action.state != "draft":
            raise ValueError(f"This route is {action.state}; only a draft can change.")
        if expected_version and expected_version != action.revision:
            raise Stale("This route changed. Refresh before acting on it.")
        if decision == "cancel":
            _close(action, "cancelled", actor, "cancelled by a person")
            return action
        if decision == "edit":
            if not (summary.strip() or body.strip()):
                raise ValueError("Give a new summary or body.")
            action.summary = summary.strip()[:255] or action.summary
            action.body = body.strip() or action.body
            action.revision += 1
            action.save(update_fields=["summary", "body", "revision"])
            append(case, "route_edited", f"{action.get_kind_display()}: edited (version {action.revision}).", actor,
                   {"route_id": str(action.id), "revision": action.revision})
            return action
        return execute(action, actor)  # under the row lock, so the sweep can't do it twice


def run_due(pk, now) -> bool:
    """The operations sweep's step: do a draft whose timer ran out, if it's still a draft."""
    with transaction.atomic():
        action = RouteAction.objects.select_for_update().filter(pk=pk, state="draft", deadline__lte=now).first()
        if action is None:
            return False
        execute(action, "system:deadline")  # under the row lock: a second sweep finds it no longer a draft
    return True


def as_json(action: RouteAction) -> dict:
    return {"id": str(action.id), "kind": action.kind, "label": action.get_kind_display(), "state": action.state,
            "summary": action.summary, "body": action.body, "revision": action.revision,
            "deadline": action.deadline.isoformat() if action.deadline else None, "ref": action.ref,
            "error": action.error, "decided_by": action.decided_by,
            "created_at": action.created_at.isoformat()}
