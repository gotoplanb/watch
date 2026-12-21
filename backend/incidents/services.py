"""
Transition service: the one place that mutates a case's incident lifecycle and writes the
matching append-only audit record (ADR-007, ADR-069). Manual (API, UI, MCP) and automatic
(Lambda timeout) paths all call through here, so the Transition shape is identical regardless of
*how* it happened (spec §3).

Every transition is idempotent: "act if still applicable", never blind "act"
(ADR-001). Callers wrap these in select_for_update where concurrency matters.
"""
import hashlib
import hmac
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import apikeys, escalation, events, flags, handoff_ai, notify, numbering, queue, timers
from .models import (
    Annotation,
    Case,
    CaseEvent,
    CaseOutcome,
    CaseStage,
    EventType,
    LinkKind,
    OnCallShift,
    Page,
    PageStatus,
    Problem,
    RecordLink,
    Status,
    Tier,
    TimelineEvent,
    Transition,
    next_tier,
)

logger = logging.getLogger(__name__)


def current_on_call(tier, at=None):
    """The active on-call shift for a tier (ADR-012), or None on a rota gap. Most
    recently-started shift wins if windows overlap."""
    at = at or timezone.now()
    return (
        OnCallShift.objects.filter(tier=tier, starts_at__lte=at, ends_at__gt=at)
        .select_related("user")
        .order_by("-starts_at")
        .first()
    )


def on_call_user(tier, at=None):
    shift = current_on_call(tier, at)
    return shift.user if shift else None


def page_on_tier_entry(case, tier) -> None:
    """Page the current on-call when a case ENTERS a tier: the incident starting at T1 or an
    escalation to T2/T3, never on ACK/RESOLVE (ADR-013). Deferred to after the transaction commits:
    paging is fire-and-forget, so a paging failure never rolls back or blocks the escalation."""
    transaction.on_commit(lambda: _page(case, tier))


def paging_topic(kind: str, ident, seed: str = "") -> str:
    """The ntfy topic for a paging target (ADR-013). `kind` is 'user' or 'tier'. When
    NTFY_TOPIC_SECRET is set, an HMAC suffix makes each topic **independently** unguessable from the
    (public) source, and the secret itself never appears in the string. Empty secret → the plain
    topic (local default), so nothing breaks before it's configured. A per-user `seed` (ADR-030) is
    mixed in for the user topic so rotating the user's keyring rolls it; tier topics pass no seed
    (shared, not one person's to rotate) and are unaffected."""
    env = settings.PAGING_ENV
    base = f"watch-{env}-{kind}-{ident}"
    secret = settings.NTFY_TOPIC_SECRET
    if not secret:
        return base
    msg = f"{env}:{kind}:{ident}" + (f":{seed}" if seed else "")
    digest = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
    return f"{base}-{digest[:12]}"


def page_group(case, tier) -> str:
    """The IRM grouping key for a case's page at a tier (ADR-073 §2). A case that came from a Sumo
    playbook uses Sumo's alert id, `sumo-<alertId>-<tier>`: the same key the playbook's dead-man's-
    switch step sends when Watch doesn't answer, so if both page, IRM shows one alert group."""
    if case.correlation_key.startswith("sumo-"):
        return f"{case.correlation_key}-{tier}"
    return f"watch-{settings.PAGING_ENV}-{case.id}-{tier}"


def page_alert(case, tier, user=None) -> dict:
    """What a provider that tracks pages (Grafana IRM, ADR-066) needs: one alert per case and tier,
    so a re-page groups with the first and leaving the tier can resolve it."""
    return {
        "uid": page_group(case, tier),
        "tier": str(tier),
        "incident": case.number,
        "assignee": user.username if user else "",
        "link": f"{settings.WATCH_PUBLIC_BASE_URL.rstrip('/')}/ui/cases/{case.id}/",
    }


def clear_page_on_tier_exit(case, tier) -> None:
    """Withdraw a tier's page once the case leaves that tier (escalated or resolved), so IRM stops
    notifying people who are no longer responsible. Only pages that were actually sent are cleared;
    ntfy has nothing to withdraw. After commit, best-effort, like paging itself."""
    transaction.on_commit(lambda: _clear_page(case, tier))


def _clear_page(case, tier) -> None:
    try:
        if not (Page.objects.filter(case=case, tier=tier, status=PageStatus.SENT)
                .exclude(topic__startswith="local:").exists()):
            return
        notify.clear(page_alert(case, tier), f"[{tier}] {case.title}"[:110])
    except Exception:  # pragma: no cover - defensive: paging must never break the domain
        logger.warning("clearing the page failed for case %s", getattr(case, "id", "?"), exc_info=True)


def _page(case, tier) -> None:
    """Send the page through the notify provider when paging is on (ADR-013/014); locally, with
    paging off, record an in-app page instead so the workspace still shows who was notified."""
    from .assessments import append
    try:
        shift = current_on_call(tier)
        user = shift.user if shift else None
        if not flags.active("paging_enabled", key=str(case.id)):
            if settings.ESCALATION_LOCAL_MODE:
                Page.objects.create(case=case, tier=tier, topic=f"local:in-app:{tier}", target=user,
                                    status=PageStatus.SENT)
                append(case, "tier_paged", f"{tier} on-call notified in the local workspace.",
                       data={"tier": str(tier), "target_id": user.pk if user else None, "transport": "in_app"})
            return
        # Per-user topic, falling back to the tier topic when the rota has a gap (ADR-013).
        topic = paging_topic("user", user.id, seed=apikeys.seed_for(user)) if user else paging_topic("tier", tier)
        alert = page_alert(case, tier, user)
        if notify.provider_name() == "grafana_irm":
            topic = f"grafana_irm:{alert['uid']}"  # IRM routes on the tier; the audit names the alert
        who = f"@{user.username}" if user else f"{tier} on-call (rota gap)"
        title = f"[{tier}] {case.title}"[:110]
        message = f"{who}: {case.number} at {tier}\n{case.title}"
        ok, err = notify.send(topic, title, message, priority="high", tags=["rotating_light"], alert=alert)
        Page.objects.create(case=case, tier=tier, topic=topic, target=user,
                            status=PageStatus.SENT if ok else PageStatus.FAILED, error="" if ok else err)
        append(case, "tier_paged", f"{tier} on-call paged ({notify.provider_name()})." if ok
               else f"Paging {tier} failed: {err}",
               data={"tier": str(tier), "target_id": user.pk if user else None, "transport": notify.provider_name(), "ok": ok})
    except Exception:  # pragma: no cover - defensive: paging must never break the domain
        logger.warning("paging failed for case %s", getattr(case, "id", "?"), exc_info=True)


def _record(case, *, to_status, to_tier, actor, reason, from_status, from_tier):
    """The engine's audit row, plus its line in the case history (the history is what the workspace
    and the RCA read; `timeline()` shows the Transition itself in place of that line)."""
    from .assessments import append
    transition = Transition.objects.create(
        case=case, from_status=from_status, from_tier=from_tier, to_status=to_status,
        to_tier=to_tier, actor=actor, reason=reason,
    )
    append(case, "lifecycle_transition", f"{from_tier} → {to_tier} · {to_status}. {reason}", str(actor),
           {"transition_id": transition.pk, "from_tier": str(from_tier), "to_tier": str(to_tier),
            "from_status": str(from_status), "to_status": str(to_status)})
    if from_status == Status.OPEN and (to_status == Status.RESOLVED or to_tier != from_tier):
        clear_page_on_tier_exit(case, from_tier)


@transaction.atomic
def acknowledge(case_id, actor: str, reason: str = "") -> Case:
    """ACK: Postgres-only, does NOT consume the task token; the SLA clock keeps running (ADR-007).
    Idempotent: re-acking is a no-op."""
    case = Case.objects.select_for_update().get(pk=case_id)
    if case.stage == CaseStage.INCIDENT and case.acknowledged_at is None:
        case.acknowledged_at = timezone.now()
        case.save(update_fields=["acknowledged_at", "updated_at"])
        _record(case, from_status=Status.OPEN, from_tier=case.current_tier, to_status=Status.OPEN,
                to_tier=case.current_tier, actor=actor, reason=reason or "acknowledged")
        events.emit("case.acknowledged", {"case_id": str(case.id), "tier": case.current_tier, "actor": actor})
    return case


@transaction.atomic
def escalate(case_id, actor: str, reason: str = "", from_tier: str | None = None) -> Case:
    """Advance one tier. Manual (actor=user) and auto (actor=system) share this path. Idempotent via
    select_for_update + applicability check: `from_tier` is the tier the caller acted from (the view a
    person saw, the ASL state that committed), and a case that has moved on is left alone, so a stale
    click or a redelivered commit never skips a tier (F-084). Reaching T3 marks the case for review
    (ADR-069 §4)."""
    case = Case.objects.select_for_update().get(pk=case_id)
    if case.stage != CaseStage.INCIDENT or (from_tier and case.current_tier != from_tier):
        return case
    target = next_tier(case.current_tier)
    if target is None:
        # At T3 with nowhere to escalate: the ASL routes this to a Fail state, which surfaces as a
        # failed execution -> alarm (ADR-001). Nothing to do app-side.
        return case

    from_tier = case.current_tier
    case.current_tier = target.value
    case.acknowledged_at = None  # new tier, not yet acknowledged
    case.current_task_token = ""  # T-prev token consumed; record_token sets the next
    case.assignee = on_call_user(target.value)  # auto-route to the new tier's on-call
    fields = ["current_tier", "acknowledged_at", "current_task_token", "assignee", "updated_at"]
    if target == Tier.T3 and not case.needs_review:
        case.needs_review, case.review_marked_by_t3_escalation = True, True
        fields += ["needs_review", "review_marked_by_t3_escalation"]
    case.save(update_fields=fields)
    if case.escalation_execution_arn.startswith("local:execution:"):
        record_tier_token(case.pk, target.value, f"local:{case.pk}:{target.value}")
    _record(case, from_status=Status.OPEN, from_tier=from_tier, to_status=Status.OPEN,
            to_tier=target.value, actor=actor, reason=reason or "escalated")
    # Narrative event alongside the structured Transition (ADR-021): captures the paging target,
    # which the Transition can't hold. The Transition stays the audit record.
    auto = actor == Transition.SYSTEM_ACTOR
    assignee = case.assignee
    paged = f"paged {assignee.username} (on-call {target.value})" if assignee else f"no on-call for {target.value}"
    verb = "Auto-escalated (SLA breach)" if auto else "Escalated"
    post_system_event(case, body=f"{verb} {from_tier}→{target.value}; {paged}.",
                      data={"from_tier": from_tier, "to_tier": target.value, "actor": actor, "auto": auto,
                            "assignee": assignee.username if assignee else None})
    events.emit("case.escalated", {
        "case_id": str(case.id), "number": case.number, "title": case.title,
        "from_tier": from_tier, "to_tier": target.value, "actor": actor, "auto": auto,
    })
    page_on_tier_entry(case, target.value)  # page the new tier's on-call (ADR-013)
    # Tier handoff brief (ADR-040): the incoming responder's first read. Post-commit so the model
    # call can never delay or roll back the escalation itself; soft-fail inside. In the real engine
    # `escalate` runs inside the commit Lambda, which reads flags through the AppConfig extension
    # layer (watch#57), so the flag governs in both runtimes (ADR-003).
    if flags.is_enabled(HANDOFF_FLAG, default=False):
        transaction.on_commit(
            lambda pk=case.id, ft=from_tier, tt=target.value, a=actor, au=auto, r=reason:
                _post_handoff_brief(pk, ft, tt, a, au, r)
        )
    return case


def _rank(tier) -> int:
    return [t.value for t in Tier].index(str(tier))


@transaction.atomic
def record_tier_token(case_id, tier: str, token: str, sla_seconds: int | None = None) -> Case:
    """Called by the record_token Lambda when Step Functions enters a tier's waitForTaskToken state
    (ADR-007). Persists the outstanding token + SLA deadline so the API can later SendTaskSuccess.
    Idempotent: safe to retry. Writes no Transition; the commit Lambda owns the audit record."""
    from .assessments import append
    case = Case.objects.select_for_update().get(pk=case_id)
    if case.stage != CaseStage.INCIDENT:
        return case  # resolved between dispatch and entry: leave it
    if case.current_tier == tier and case.current_task_token == token and case.sla_deadline_at:
        return case
    if _rank(tier) < _rank(case.current_tier):
        return case  # a slow or retried record for a tier the case has left: never move it back (F-084)
    if sla_seconds is None:
        sla_seconds = timers.seconds(f"tier_sla_{str(tier).lower()}")  # the catalog, this mode (#77)
    case.current_tier = tier
    case.current_task_token = token
    case.sla_deadline_at = timezone.now() + timedelta(seconds=sla_seconds)
    case.assignee = on_call_user(tier)  # auto-route to this tier's on-call (ADR-012)
    case.save(update_fields=["current_tier", "current_task_token", "sla_deadline_at", "assignee", "updated_at"])
    append(case, "tier_timer_started", f"{tier} escalation timer started.",
           data={"tier": str(tier), "sla_seconds": sla_seconds, "deadline": case.sla_deadline_at.isoformat()})
    return case


@transaction.atomic
def resolve(case_id, actor: str, reason: str = "", from_tier: str | None = None) -> Case:
    """RESOLVE: ends the incident stage. Consuming the token (via the caller / send_outcome) ends the
    execution in Succeed, so no zombie timer can later auto-escalate (ADR-007). A case marked for
    review moves to review; otherwise it closes (ADR-069 §4). `from_tier` as for escalate: a resolve
    from a tier the case has left is a no-op, as the stale task token makes it in the cloud (F-084)."""
    case = Case.objects.select_for_update().get(pk=case_id)
    if case.stage != CaseStage.INCIDENT or (from_tier and case.current_tier != from_tier):
        return case
    now = timezone.now()
    case.stage = CaseStage.REVIEW if case.needs_review else CaseStage.CLOSED
    case.outcome, case.resolved_at = CaseOutcome.RESOLVED, now
    case.closed_at = None if case.needs_review else now
    case.current_task_token = ""  # consumed
    case.save(update_fields=["stage", "outcome", "resolved_at", "closed_at", "current_task_token", "updated_at"])
    _record(case, from_status=Status.OPEN, from_tier=case.current_tier, to_status=Status.RESOLVED,
            to_tier=case.current_tier, actor=actor, reason=reason or "resolved")
    events.emit("case.resolved", {
        "case_id": str(case.id), "number": case.number, "title": case.title,
        "tier": case.current_tier, "actor": actor, "stage": case.stage,
    })
    # ADR-073: the stage the resolve moved it to is its own event, so hooks can react to either.
    events.emit("case.review" if case.stage == CaseStage.REVIEW else "case.closed",
                {"case_id": str(case.id), "outcome": case.outcome, "actor": actor})
    return case


@transaction.atomic
def set_review(case_id, *, user, needed: bool, reason: str = "") -> Case:
    """Mark or unmark a case for review (ADR-069 §4). T2 or T3 may mark it; a mark set by
    escalation to T3 can only be cleared by T3. A closed, resolved case marked later moves to review."""
    from . import permissions
    from .assessments import append
    case = Case.objects.select_for_update().get(pk=case_id)
    rank = permissions.user_tier_rank(user)
    if rank < 1:
        raise PermissionError("Marking a case for review needs T2 or T3.")
    if not needed and case.review_marked_by_t3_escalation and rank < 2:
        raise PermissionError("This case reached T3; only T3 can clear its review.")
    if case.stage == CaseStage.REVIEW and not needed:
        raise ValueError("The case is already in review; finish or close the review instead.")
    case.needs_review = needed
    if not needed:
        case.review_marked_by_t3_escalation = False
    fields = ["needs_review", "review_marked_by_t3_escalation", "updated_at"]
    if needed and case.stage == CaseStage.CLOSED and case.outcome == CaseOutcome.RESOLVED:
        case.stage, case.closed_at = CaseStage.REVIEW, None
        fields += ["stage", "closed_at"]
        events.emit("case.review", {"case_id": str(case.id), "outcome": case.outcome, "actor": str(user.pk)})
    case.save(update_fields=fields)
    append(case, "review_marked" if needed else "review_cleared",
           reason or ("Marked for review." if needed else "Review no longer needed."), str(user.pk))
    return case


class ActionError(ValueError):
    """An incident action that can't apply: `status` is the HTTP status the caller should use."""

    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def act(case, action: str, *, actor: str, reason: str = "", expected_tier: str | None = None) -> Case:
    """The one implementation of acknowledge / escalate / resolve for every caller (API, UI, MCP).
    In the real engine escalate/resolve only send the outcome; the commit Lambda writes the state
    (ADR-007). Locally the engine is short-circuited and services commit directly."""
    if case.stage != CaseStage.INCIDENT:
        raise ActionError(f"{case.number} is not an open incident (stage: {case.stage}).")
    if expected_tier and expected_tier != case.current_tier:
        raise ActionError(f"{case.number} is at {case.current_tier}, not {expected_tier}.")
    if action == "ack":
        return acknowledge(case.id, actor=actor, reason=reason)
    if action not in ("escalate", "resolve"):
        raise ActionError("Choose ack, escalate, or resolve.", status=400)
    outcome = escalation.OUTCOME_ESCALATE if action == "escalate" else escalation.OUTCOME_RESOLVE
    # Act on what the caller saw: `case` was read before this call, and its token is that tier's, so
    # in the cloud a stale view's token is rejected; locally from_tier does the same (F-084).
    seen = case.current_tier
    sent = escalation.send_outcome(case, outcome, actor=actor, reason=reason)
    if settings.ESCALATION_LOCAL_MODE:
        commit = escalate if action == "escalate" else resolve
        after = commit(case.id, actor=actor, reason=reason, from_tier=seen)
    elif not sent and action == "resolve" and escalation.execution_ended(case):
        return _resolve_orphan(case, actor, reason, seen)
    else:
        case.refresh_from_db()
        after = case
    # Locally the commit is done, so check it. In the cloud it lands later, through the commit Lambda;
    # only a token the engine refused tells us now that the case had moved on.
    if settings.ESCALATION_LOCAL_MODE or not sent:
        _check_landed(action, seen, after)
    return after


def _resolve_orphan(case, actor, reason, seen) -> Case:
    """The execution ended without resolving (EscalationExhausted after T3, or aborted), so no commit
    Lambda will ever write this case again: the API resolves it itself (F-084, ADR-077)."""
    after = resolve(case.id, actor=actor, reason=reason, from_tier=seen)
    _check_landed("resolve", seen, after)
    post_system_event(after, body="Resolved directly: the escalation execution had already ended.",
                      data={"actor": actor, "execution": case.escalation_execution_arn})
    return after


def _check_landed(action, seen, after) -> None:
    """A stale view's action is refused, not silently dropped (F-084). An escalate that finds the case
    already at the next tier (a double-click, the SLA beat them to it) got what it asked for."""
    if action == "escalate":
        target = next_tier(seen)
        if target is None or after.current_tier == target.value:
            return
    elif after.stage != CaseStage.INCIDENT:
        return
    where = f"at {after.current_tier}" if after.stage == CaseStage.INCIDENT else f"now {after.stage}"
    raise ActionError(f"{after.number} moved on before your {action} landed ({where}); reload and decide again.")


# --- Timeline events, annotations, and RCA assembly (ADR-021) ---

def _event(record, *, type_, kind, actor, body, data=None):
    """A history entry on a case (CaseEvent) or a problem (TimelineEvent)."""
    if isinstance(record, Case):
        from .assessments import append
        return append(record, kind, body, actor, data or {})
    return TimelineEvent.objects.create(record=record, type=type_, actor=actor, body=body, data=data or {})


@transaction.atomic
def add_note(record, actor: str, body: str):
    """A human note on a case or problem history."""
    return _event(record, type_=EventType.NOTE, kind="comment", actor=actor, body=body)


@transaction.atomic
def post_system_event(record, body: str, data: dict | None = None):
    """Engine/automation narrative; complements a Transition (which stays the audit record)."""
    return _event(record, type_=EventType.SYSTEM, kind="system_event", actor="system", body=body, data=data)


@transaction.atomic
def post_ai_event(record, body: str, actor: str = "argus", data: dict | None = None):
    """An AI-assisted finding (§8 / #17): the hook an assistant posts through, so its findings land
    in the history and feed the RCA."""
    return _event(record, type_=EventType.AI, kind="ai_event", actor=actor, body=body, data=data)


@transaction.atomic
def annotate_event(target, *, author, body: str = "", tag: str = "note") -> Annotation:
    """Attach an annotation/tag to any history entry: a Transition, a CaseEvent or a problem's
    TimelineEvent. Never mutates the entry, so an authoritative Transition stays intact."""
    annotation = Annotation.objects.create(target=target, author=author, body=body, tag=tag)
    if isinstance(target, CaseEvent):
        from .assessments import append
        append(target.case, "event_annotated", body or f"Tagged source event: {tag}",
               author.username if author else "system", {"source_event_id": target.pk, "annotation_id": annotation.pk, "tag": tag})
    return annotation


def actor_labels(actors) -> dict:
    """Map stored actor strings to display names. Human actions record the user's pk (it flows
    unchanged through SendTaskSuccess and the commit Lambda, and survives a rename); everything
    else (`system:*`, usernames on notes) is already readable. One query for the whole batch."""
    from django.contrib.auth.models import User  # lazy: services stays light at import

    actors = {str(a) for a in actors if a is not None}
    ids = [int(a) for a in actors if a.isdigit()]
    names = {str(pk): name for pk, name in User.objects.filter(pk__in=ids).values_list("pk", "username")}
    return {a: names.get(a, a) for a in actors}


def actor_label(actor) -> str:
    return actor_labels([actor]).get(str(actor), str(actor))


def timeline(record):
    """Merged, time-ordered history. A case: its CaseEvents plus its engine Transitions inline. A
    problem: its TimelineEvents. Each item carries its annotations prefetched.
    Items: {kind: transition|event, at, obj, target: 'kind:id'}."""
    items = []
    if isinstance(record, Case):
        events = list(record.history.exclude(kind="lifecycle_transition").prefetch_related("annotations__author"))
        answered = {e.data.get("pending_id") for e in events if e.kind in ("handoff_ready", "handoff_failed")}
        items += [{"kind": "event", "at": e.occurred_at, "obj": e, "target": f"case_event:{e.pk}"}
                  for e in events if e.pk not in answered]
        items += [{"kind": "transition", "at": t.at, "obj": t, "target": f"transition:{t.id}"}
                  for t in record.transitions.prefetch_related("annotations__author")]
    else:
        items += [{"kind": "event", "at": e.occurred_at, "obj": e, "target": f"event:{e.id}"}
                  for e in record.events.prefetch_related("annotations__author")]
    labels = actor_labels(i["obj"].actor for i in items)
    for i in items:
        i["obj"].actor_label = labels.get(i["obj"].actor, i["obj"].actor)
    items.sort(key=lambda i: i["at"])
    return items


_RCA_FLAG_TAGS = {"unexpected", "root-cause", "contributing"}


_DEFAULT_REASONS = ("", "resolved", "escalated", "acknowledged")


def _rca_transition_head(obj) -> str:
    """The RCA row for a Transition. The human's own words (ADR-041/042: why they escalated, what
    fixed it) are the most RCA-relevant thing on the row and are quoted; the default filler reasons
    are not — an ack whose only content IS its reason renders that reason as the row itself."""
    said = "" if obj.reason in _DEFAULT_REASONS else obj.reason
    if obj.to_status == Status.RESOLVED and obj.from_status != Status.RESOLVED:
        what = f"resolved (at {obj.to_tier})"
    elif obj.from_tier != obj.to_tier:
        what = f"escalated {obj.from_tier}→{obj.to_tier}"
    else:
        what, said = obj.reason or "updated", ""
    quoted = f' — "{said}"' if said else ""
    who = getattr(obj, "actor_label", None) or actor_label(obj.actor)
    return f"**transition** — {what} · actor `{who}`{quoted}"


def _rca_evidence_lines(obj) -> list:
    """The check and result under an evidence entry, so the RCA shows what was observed."""
    if getattr(obj, "kind", None) != "evidence_added":
        return []
    lines = [f"    - Source event: `{obj.pk}` · {obj.data.get('source', 'operator')}"]
    for label, value in (("Check", obj.data.get("query")), ("Result", obj.data.get("result"))):
        if value:
            lines.append(f"    - {label}: " + str(value).replace("\n", "\n      "))
    return lines


def _rca_line(item) -> str:
    """One Markdown timeline row (event + its annotations) for the RCA assembly."""
    obj = item["obj"]
    ts = item["at"].strftime("%Y-%m-%d %H:%M:%S %Z").strip() if item["at"] else "?"
    if item["kind"] == "transition":
        head = _rca_transition_head(obj)
    else:
        who = getattr(obj, "actor_label", None) or obj.actor or "system"
        head = f"**{getattr(obj, 'kind', None) or obj.type}** · `{who}` — {obj.body}"
    lines = [f"- `{ts}` {head}", *_rca_evidence_lines(obj)]
    for a in obj.annotations.all():
        who = a.author.username if a.author else "unknown"
        note = f" — {a.body}" if a.body else ""
        lines.append(f"    - _[{a.tag}]_ {who}{note}")
    return "\n".join(lines)


def rca_markdown(case) -> str:
    """Assemble the full annotated history into a structured RCA Markdown document: the clean,
    reviewable input to a root-cause writeup and the AI handoff brief."""
    items = timeline(case)
    ack = (
        f"{case.acknowledged_at:%Y-%m-%d %H:%M:%S %Z}".strip()
        if case.acknowledged_at
        else "—"
    )
    out = [
        f"# RCA — {case.title}",
        "",
        f"- **Case:** `{case.number}`",
        f"- **Source:** {case.source}",
        f"- **Stage / Tier:** {case.stage} · {case.current_tier}",
        f"- **Opened:** {case.created_at:%Y-%m-%d %H:%M:%S %Z}".strip(),
        f"- **Acknowledged:** {ack}",
        "",
        "## Timeline",
        "",
    ]
    out += [_rca_line(i) for i in items] if items else ["_(no events)_"]
    out += ["", "## Flagged for RCA", ""]
    flagged = [
        (item, a)
        for item in items
        for a in item["obj"].annotations.all()
        if a.tag in _RCA_FLAG_TAGS
    ]
    if flagged:
        for item, a in flagged:
            who = a.author.username if a.author else "unknown"
            ts = item["at"].strftime("%Y-%m-%d %H:%M:%S") if item["at"] else "?"
            out.append(f"- **{a.tag}** @ `{ts}` ({who}): {a.body or '—'}")
    else:
        out.append("_(none flagged)_")
    out += ["", "## Root cause", "", "_(to be completed)_", "", "## Follow-ups", "", "_(to be completed)_", ""]
    return "\n".join(out)


RCA_AI_FLAG = "rca_ai_draft"
HANDOFF_FLAG = "handoff_brief"


def _humanize_since(dt) -> str:
    mins = int((timezone.now() - dt).total_seconds() // 60)
    if mins < 60:
        return f"{mins} min"
    return f"{mins // 60} h {mins % 60} min"


def _handoff_ctx(incident, from_tier, to_tier, actor, auto, reason) -> dict:  # incident: a Case
    who = "the SLA clock" if auto else actor_label(actor)
    triage = ""
    if incident.triage_verdict:
        triage = (f"{incident.triage_verdict} "
                  f"({incident.triage_responsibility}/{incident.triage_fault_domain})")
    return {
        "from_tier": from_tier, "to_tier": to_tier, "auto": auto,
        "actor_label": who, "reason": reason or "",
        "source": incident.source, "triage": triage,
        "open_for": _humanize_since(incident.created_at),
        "event_count": len(timeline(incident)),
    }


def _post_handoff_brief(case_id, from_tier, to_tier, actor, auto, reason) -> None:
    """Reserve the brief's place in the history, then get it written (ADR-042).

    A pending entry appears at once, so the incoming responder sees "writing the brief" rather than
    a history that silently grows an entry seconds later. The model call happens off the request:
    enqueued when a worker exists, inline when it doesn't. Best-effort by contract (ADR-040): the
    escalation already committed."""
    try:
        case = Case.objects.get(pk=case_id)
        event = post_ai_event(
            case, body="", actor="system:handoff",
            data={"kind": "handoff", "status": "pending", "to_tier": to_tier,
                  "ctx": _handoff_ctx(case, from_tier, to_tier, actor, auto, reason)},
        )
    except Exception:
        logger.warning("handoff brief could not be started for case %s -> %s", case_id, to_tier, exc_info=True)
        return

    if queue.is_async():
        queue.enqueue("handoff", event.id)
        return
    try:
        write_handoff_brief(event.id)
    except Exception:
        logger.warning("handoff brief failed for case %s -> %s", case_id, to_tier, exc_info=True)


def latest_handoff(case):
    """The case's newest handoff brief as it stands: its ready or failed answer, else the pending
    entry. None if no brief was ever started."""
    pending = case.history.filter(kind="ai_event", data__kind="handoff").order_by("-pk").first()
    if pending is None:
        return None
    return handoff_result(pending) or pending


def handoff_result(pending):
    """The ready or failed entry answering a pending handoff entry, if any."""
    return (CaseEvent.objects.filter(case_id=pending.case_id, kind__in=["handoff_ready", "handoff_failed"],
                                     data__pending_id=pending.pk).order_by("-id").first())


def write_handoff_brief(event_id) -> CaseEvent:
    """Answer a pending handoff entry (ADR-042): the worker's half of the job, and the one
    implementation both the inline and queued paths call. The history is append-only, so the brief
    is a new `handoff_ready` entry pointing at the pending one.

    Idempotent (at-least-once redelivery is safe): an already-answered entry returns its answer. On
    failure a `handoff_failed` entry is appended, so the UI stops spinning and says so, and the
    error re-raised, leaving the SQS message for redrive."""
    from .assessments import append
    pending = CaseEvent.objects.get(pk=event_id)
    data = dict(pending.data or {})
    if data.get("status") != "pending":
        return pending
    if (done := handoff_result(pending)) is not None and done.kind == "handoff_ready":
        return done
    try:
        result = handoff_ai.brief(dict(data.get("ctx") or {}), rca_markdown(pending.case))
    except Exception:
        append(pending.case, "handoff_failed", "The handoff brief could not be written.", pending.actor,
               {"kind": "handoff", "status": "failed", "pending_id": pending.pk, "to_tier": data.get("to_tier")})
        raise
    return append(pending.case, "handoff_ready", result.text, pending.actor,
                  {"kind": "handoff", "status": "ready", "pending_id": pending.pk, "to_tier": data.get("to_tier"),
                   "provider": result.provider, "model": result.model})


# --- Generic record links (ADR-031) — Jira-style issue-links across record types ---

# Human number prefix → model. Records without a number (e.g. Check probes) aren't resolvable
# by number and are linkable only programmatically for now.
_LINK_MODELS = {"CASE": Case, "PRB": Problem}


def record_for_number(number: str):
    """Resolve a human record number (CASE-/PRB-) to its record, or None. Forgiving about case,
    zeros and the group dash (`numbering.canonical`): ``case-7`` and ``CASE-0000-0007`` match."""
    number = numbering.canonical(number)
    if number is None:
        return None
    return _LINK_MODELS[number.partition("-")[0]].objects.filter(number=number).first()


def _label(record) -> str:
    return getattr(record, "number", None) or str(getattr(record, "id", record))


def link_records(from_record, to_record, *, kind: str, actor: str = "system"):
    """Create a directed link (from_record `kind` to_record) and narrate it on both timelines.
    Returns (link, created). Idempotent on the exact (from,to,kind) tuple; refuses self-links."""
    from django.contrib.contenttypes.models import ContentType

    if kind not in LinkKind.values:
        kind = LinkKind.RELATES_TO
    from_ct = ContentType.objects.get_for_model(from_record)
    to_ct = ContentType.objects.get_for_model(to_record)
    if from_ct == to_ct and str(from_record.pk) == str(to_record.pk):
        return None, False  # no self-links
    link, created = RecordLink.objects.get_or_create(
        from_content_type=from_ct, from_object_id=str(from_record.pk),
        to_content_type=to_ct, to_object_id=str(to_record.pk), kind=kind,
        defaults={"created_by": None},
    )
    if created:
        label = dict(LinkKind.choices)[kind]
        post_system_event(from_record, f"Linked — {label} {_label(to_record)} (by {actor})")
        post_system_event(to_record, f"Linked — {_label(from_record)} {label} this (by {actor})")
    return link, created


def links_json(record) -> list[dict]:
    """A record's links as every interface returns them (ADR-080)."""
    return [{"kind": row["kind_label"], "direction": row["direction"], "other": row["other_label"]}
            for row in links_for(record)]


def links_for(record):
    """All links touching `record`, each as a display row: {id, kind, kind_label, direction, other,
    other_label}. `direction` is 'out' (record is the from side) or 'in' (record is the to side)."""
    from django.contrib.contenttypes.models import ContentType

    ct = ContentType.objects.get_for_model(record)
    oid = str(record.pk)
    labels = dict(LinkKind.choices)
    rows = []
    qs = RecordLink.objects.filter(from_content_type=ct, from_object_id=oid).select_related(
        "to_content_type"
    ) | RecordLink.objects.filter(to_content_type=ct, to_object_id=oid).select_related(
        "from_content_type"
    )
    for link in qs:
        outgoing = link.from_content_type_id == ct.id and link.from_object_id == oid
        other = link.to_record if outgoing else link.from_record
        if other is None:  # pragma: no cover - dangling GFK (target deleted)
            continue
        rows.append({
            "id": link.id, "kind": link.kind, "kind_label": labels[link.kind],
            "direction": "out" if outgoing else "in", "other": other, "other_label": _label(other),
        })
    return rows


def unlink(link_id) -> bool:
    """Delete a link by id. Returns True if one was removed."""
    deleted, _ = RecordLink.objects.filter(pk=link_id).delete()
    return bool(deleted)
