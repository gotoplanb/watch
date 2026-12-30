"""
Watch MCP server (ADR-038) — the AI-assistant tool surface, modeled on conduct's.

An MCPServer (mcp 2.x; streamable HTTP, stateless; serves the 2026-07-28 revision via server/discover and
legacy initialize clients) run as a SEPARATE process from the same image
(`manage.py mcp`, the ADR-025/032 same-image-different-command pattern). The ASGI middleware
below resolves the bearer to a Django USER — either a `wm_` MCP key (ADR-029/030-derived,
Claude Code/Desktop) or an OAuth access token (claude.ai connectors, `oauth.py`) — and stashes
the user id in a contextvar every tool reads.

**Uniform tools, server-side authz:** every user sees the same tool list; what a call may DO
is decided per object at call time by the same `permissions`/`services` the web UI uses
(tier-or-higher, ADR-008), with instructive denials. Actions are attributed to the human —
transitions from MCP are indistinguishable from web-UI ones in the audit trail. Mode changes
need T2 or T3 and a reason (ADR-053): same tools, different powers.

Tools are sync functions (run in a worker thread, where the Django ORM is fine);
only the auth middleware is async.
"""
import contextvars
import functools
from urllib.parse import urlparse

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth.models import User
from mcp.server import MethodMiddleware
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from . import apikeys, authentication, checks, feed, mcp_apps, mcp_events, oauth, permissions, services
from .models import OPEN_STAGES, Case, CaseStage, FeedSubscriber

# Set per-request by the auth middleware; read by the tools.
_principal: contextvars.ContextVar[int | None] = contextvars.ContextVar("mcp_user_id", default=None)
# A `wf_` status-feed subscriber (ADR-078). Set INSTEAD of _principal, so every case tool refuses it.
_feed_subscriber: contextvars.ContextVar[int | None] = contextvars.ContextVar("mcp_feed_subscriber", default=None)


def _transport_security() -> TransportSecuritySettings:
    """The SDK's DNS-rebinding guard defaults to localhost-only, which 421s every request once
    we're behind a public/tunnel host. Allow our public origin plus localhost (conduct's fix)."""
    host = urlparse(settings.MCP_PUBLIC_BASE_URL.rstrip("/")).netloc or "localhost:8011"
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[host, f"{host}:*", "localhost:*", "127.0.0.1:*", "[::1]:*"],
        allowed_origins=[settings.MCP_PUBLIC_BASE_URL.rstrip("/"),
                         "http://localhost:*", "http://127.0.0.1:*"],
    )


class PrincipalToolList(MethodMiddleware):
    """Each caller lists only what it can use (ADR-078): a `wf_` feed subscriber sees the feed tool and
    no prompts; a user sees everything but the feed tool. Calls are still enforced per tool (the
    `_tool` wrapper and `_user()`); this keeps a client, or a model, from offering what would refuse.
    List results default to a private cache scope, so one caller's list is never served to another."""

    @staticmethod
    def _is_feed() -> bool:
        return _feed_subscriber.get() is not None and _principal.get() is None

    async def on_list_tools(self, ctx, params, call_next):
        result = await call_next(ctx, params)
        feed_only = self._is_feed()
        result.tools = [t for t in result.tools if (t.name in FEED_TOOLS) == feed_only]
        return result

    async def on_list_prompts(self, ctx, params, call_next):
        result = await call_next(ctx, params)
        if self._is_feed():
            result.prompts = []
        return result


# mcp 2.x: answers server/discover (the 2026-07-28 core) and legacy initialize. MCP Events (ADR-078 §6) is
# added only while the `mcp_events` flag is on when this process starts; MCP Apps cards (ADR-084) while
# `mcp_apps` is (default on).
mcp = MCPServer("Watch", extensions=[*mcp_events.extensions(_feed_subscriber.get, _principal.get),
                                     *mcp_apps.extensions()],
                middleware=[PrincipalToolList()])


FEED_TOOLS = {"list_status_updates", "answer_request", "send_message"}  # the only tools a feed subscriber may call


def _tool(fn):
    """Register a SYNC tool body behind an async wrapper that runs it through Django's
    sync_to_async (thread_sensitive), so every tool shares Django's sync thread semantics. functools.wraps carries the real signature/doc through for the tool schema;
    the sync function itself is returned so tests call it directly.

    The wrapper also refuses any tool but the feed's to a caller with no user (a `wf_` feed
    subscriber, ADR-078), whatever the tool body checks first. mcp 2.x shows the caller only
    "Error executing tool <name>" for an exception unless it is a ToolError, so the expected,
    instructive failures (ValueError, PermissionError, LookupError) are re-raised as ToolError with
    their message; anything unexpected stays hidden."""
    @functools.wraps(fn)
    async def wrapper(**kwargs):
        if fn.__name__ not in FEED_TOOLS and _principal.get() is None:
            raise ToolError("not authenticated")
        try:
            return await sync_to_async(fn, thread_sensitive=True)(**kwargs)
        except (ValueError, PermissionError, LookupError) as exc:
            raise ToolError(str(exc)) from exc

    meta = mcp_apps.tool_meta(fn.__name__)  # a card, if the tool has one (ADR-084), and its data as structuredContent
    mcp.tool(meta=meta, structured_output=True if meta else None)(wrapper)
    return fn


def _user() -> User:
    user_id = _principal.get()
    user = User.objects.filter(pk=user_id, is_active=True).first() if user_id else None
    if user is None:
        raise ValueError("not authenticated")
    return user


def _summary(case: Case) -> dict:
    return {
        "number": case.number,
        "title": case.title,
        "stage": case.stage,
        "outcome": case.outcome,
        "tier": case.current_tier if case.promoted_at else None,
        "acknowledged": case.acknowledged_at is not None,
        "needs_review": case.needs_review,
        "assignee": case.assignee.username if case.assignee else None,
        "source": case.source,
        "customer": case.customer,
        "service": case.service,
        "assessment_status": case.assessment_status,
        "sla_deadline_at": case.sla_deadline_at.isoformat() if case.sla_deadline_at else None,
        "triage": {
            "responsibility": case.triage_responsibility,
            "fault_domain": case.triage_fault_domain,
            "verdict": case.triage_verdict,
        },
        "created_at": case.created_at.isoformat(),
        "link": f"{settings.WATCH_PUBLIC_BASE_URL.rstrip('/')}/ui/cases/{case.id}/",
    }


def _get(number: str) -> Case | None:
    return services.record_for_number(number) if number.strip().upper().startswith("CASE") else None


def _denied(user, case) -> dict:
    tier = permissions.user_tier_rank(user)
    held = f"you hold {['T1', 'T2', 'T3'][tier]}" if tier >= 0 else "you hold no tier role"
    return {"error": f"acting on {case.number} requires {case.current_tier}-or-higher; "
                     f"{held}. Ask someone at that tier, or escalate from your own tier."}


def _act(number: str, action: str, actor_user, reason: str, expected_tier: str = "") -> dict:
    """The incident actions, through the one implementation every caller shares (services.act).
    `expected_tier` is the tier the caller saw (ADR-077, as the API's and `wt --expect`): a case that has
    moved on since is refused instead of acted on."""
    case = _get(number)
    if case is None:
        return {"error": f"no case {number!r}"}
    if not permissions.can_act_on(actor_user, case):
        return _denied(actor_user, case)
    try:
        case = services.act(case, action, actor=str(actor_user.pk), reason=reason,
                            expected_tier=(expected_tier or "").strip().upper() or None)
    except services.ActionError as exc:
        return {"error": str(exc)}
    return _summary(case)


# --- tools: read ---

@_tool
def list_cases(stage: str = "open", tier: str = "", limit: int = 20) -> list[dict]:
    """List cases, newest first. stage: open (assessing or incident) | assessing | incident |
    review | closed | all. tier: T1 | T2 | T3 to filter incidents."""
    _user()
    qs = Case.objects.select_related("assignee").order_by("-created_at")
    stage = stage.lower()
    if stage == "open":
        qs = qs.filter(stage__in=OPEN_STAGES)
    elif stage in CaseStage.values:
        qs = qs.filter(stage=stage)
    if tier:
        qs = qs.filter(current_tier=tier.upper(), promoted_at__isnull=False)
    return [_summary(c) for c in qs[: max(1, min(limit, 100))]]


@_tool
def get_case(number: str) -> dict:
    """Full detail for one case (e.g. CASE-0000-0042): summary, history, tier transitions, triage
    decisions, and linked records."""
    _user()
    case = _get(number)
    if case is None:
        return {"error": f"no case {number!r}"}
    from .serializers import CaseSerializer
    # MCP's conveniences, then every field of the API's case detail exactly as the API renders it
    # (ADR-080: read parity; the API's representation wins where both have a field).
    detail = {**_summary(case), **CaseSerializer(case).data}
    transitions = list(case.transitions.all())
    names = services.actor_labels(t.actor for t in transitions)
    detail["transitions"] = [
        {"from": f"{t.from_status}/{t.from_tier}", "to": f"{t.to_status}/{t.to_tier}",
         "actor": t.actor, "actor_name": names.get(t.actor, t.actor), "reason": t.reason,
         "at": t.at.isoformat()}
        for t in transitions
    ]
    detail["history"] = [
        {"kind": e.kind, "actor": e.actor, "body": e.body, "at": e.occurred_at.isoformat()}
        for e in case.history.order_by("-occurred_at", "-pk")[:50]
    ]
    detail["triage_decisions"] = [
        {"verdict": d.verdict, "responsibility": d.responsibility, "fault_domain": d.fault_domain,
         "disposition": d.disposition, "mode": d.mode, "confidence": d.confidence,
         "provider": d.provider, "rationale": d.rationale, "actor": d.actor,
         "at": d.created_at.isoformat()}
        for d in case.triage_decisions.all()
    ]
    detail["links"] = services.links_json(case)
    from . import operations_api
    detail["communications"] = [operations_api.communication_json(c) for c in case.communications.all()]
    detail["engagements"] = [operations_api.engagement_json(e) for e in case.engagements.all()]
    detail["corrective_actions"] = [operations_api.remediation_json(t) for t in case.remediations.all()]
    detail["next"] = _next_steps(case)
    return detail


@_tool
def get_operating_mode() -> dict:
    """The operating mode (ADR-035/053): highway (default) or race. In race mode: who opened it,
    when, why, and whether the "still racing?" prompt is due. In highway: any open AI suggestion."""
    from . import modes
    _user()
    return modes.status()


# --- tools: act (tier-or-higher enforced server-side, ADR-008) ---

@_tool
def acknowledge(number: str, reason: str = "", expected_tier: str = "") -> dict:
    """Acknowledge a case's incident at its current tier. Does NOT stop the SLA clock (ADR-007).
    Pass expected_tier (the tier you saw) so a case that has moved on is refused, not acted on."""
    return _act(number, "ack", _user(), reason, expected_tier)


@_tool
def escalate(number: str, reason: str = "", expected_tier: str = "") -> dict:
    """Escalate a case's incident one tier (needs the current tier or higher). Reaching T3 marks
    the case for review. Pass expected_tier (the tier you saw): if someone already escalated, you're
    refused instead of escalating it a second time."""
    return _act(number, "escalate", _user(), reason, expected_tier)


@_tool
def resolve(number: str, reason: str = "", expected_tier: str = "") -> dict:
    """Resolve a case's incident (needs the current tier or higher). A case marked for review moves
    to review; otherwise it closes. Pass expected_tier (the tier you saw) so a case that has moved
    to another tier since is refused, not resolved out from under its new owner."""
    return _act(number, "resolve", _user(), reason, expected_tier)


@_tool
def add_note(number: str, body: str) -> dict:
    """Add a note to a case's history, at any stage."""
    user = _user()
    case = _get(number)
    if case is None:
        return {"error": f"no case {number!r}"}
    if not body.strip():
        return {"error": "write the note first"}
    services.add_note(case, actor=user.username, body=body.strip())
    return _summary(case)


@_tool
def mark_for_review(number: str, needed: bool = True, reason: str = "") -> dict:
    """Mark (or clear) a case for RCA review (ADR-069 §4). T2 or T3; a mark set by escalation to
    T3 can only be cleared by T3. A closed, resolved case marked later moves to review."""
    user = _user()
    case = _get(number)
    if case is None:
        return {"error": f"no case {number!r}"}
    try:
        case = services.set_review(case.pk, user=user, needed=needed, reason=reason)
    except (PermissionError, ValueError) as exc:
        return {"error": str(exc)}
    return _summary(case)


@_tool
def run_session_check(session_id: str = "", user_id: str = "") -> dict:
    """Run a Session Check (ADR-022): look for error spans for a session correlation id (or a
    customer/user id) in the trace backend. A failing check may open a case at the incident stage
    via the T0 bridge (ADR-036)."""
    _user()
    try:
        return checks.manual_json(session_id, user_id)
    except ValueError as exc:
        return {"error": str(exc)}


# --- tools: the rest of the case life cycle (ADR-068) ---------------------------------------------
# Every workspace action, communication and review step is reachable here, so a person and their
# assistant can work a case end to end without the browser. Each tool runs the same form, handler and
# permission check as the page and the API (operations_api.perform_*), and returns the case as it now
# stands plus the history entries the step added and what's left to do.


def _next_steps(case) -> list[str]:
    """What a responder would most likely do next at this stage, to keep a conversation moving."""
    if case.stage == "assessing":
        if case.assessment_status == "monitoring":
            return ["recheck evidence (add_evidence / run_check)", "conclude, then promote or close_no_issue"]
        if not case.history.filter(kind="evidence_added").exists():
            return ["add_evidence or run_check", "conclude"]
        return ["conclude", "promote (degraded) or close_no_issue (no issue) or monitor"]
    if case.stage == "incident":
        steps = [] if case.acknowledged_at else ["acknowledge"]
        if case.communications.filter(state__in=["review", "expired"]).exists():
            steps.append("review the pending communication (list_communications / send_communication)")
        steps += ["record_action / add_note as you work", "escalate or resolve"]
        if not case.needs_review:
            steps.append("mark_for_review if this needs an RCA")
        return steps
    if case.stage == "review":
        return ["draft_rca, then apply_rca_drafts / edit_rca_section", "curate_rca, add_corrective_action",
                "send_rca_to_t3", "T3: approve_rca_sections, then finalize_rca"]
    return []


def _done(case, added=()) -> dict:
    case.refresh_from_db()
    return {"case": _summary(case), "added": list(added), "next": _next_steps(case)}


def _workspace(number: str, action: str, payload: dict, files=None) -> dict:
    from . import operations_api
    user = _user()
    case = _get(number)
    if case is None:
        return {"error": f"no case {number!r}"}
    code, body = operations_api.perform_action(user, case, action, payload, files)
    if code != 200:
        errors = body.get("errors")
        return {"error": body["detail"], **({"fields": errors} if errors else {})}
    return _done(case, body["events"])


@_tool
def open_case(title: str, signal: str, customer: str = "", service: str = "", supplier: str = "",
              source: str = "operator") -> dict:
    """Open a case by hand at the assessing stage (what "new assessment" does on the page). You
    become its owner. source: operator | customer | supplier | monitor."""
    import uuid

    from . import assessments, automation
    from .assessment_forms import SignalForm
    user = _user()
    if permissions.user_tier_rank(user) < 0:
        return {"error": "a responder role is required to open cases"}
    form = SignalForm({"title": title, "signal": signal, "customer": customer, "service": service,
                       "supplier": supplier, "source": source, "source_event_id": str(uuid.uuid4())})
    if not form.is_valid():
        return {"error": "check the fields", "fields": form.errors.get_json_data()}
    data = {**form.cleaned_data, "source_event_id": str(form.cleaned_data["source_event_id"])}
    case, _ = assessments.receive(**data, actor=user.username, assignee=user)
    automation.schedule(case)
    return _done(case)


@_tool
def add_evidence(number: str, summary: str, result: str, query: str = "", source: str = "operator") -> dict:
    """Record evidence on a case: what you checked (query), what you saw (result) and a one-line
    summary. While assessing, new evidence clears an earlier conclusion."""
    return _workspace(number, "evidence", {"summary": summary, "result": result, "query": query,
                                           "source": source})


@_tool
def list_saved_checks() -> list[dict]:
    """The saved diagnostic checks run_check can run, with their ids."""
    from .models import DiagnosticRule
    _user()
    return [{"id": r.pk, "name": r.name, "provider": r.provider} for r in DiagnosticRule.objects.order_by("name")]


@_tool
def run_check(number: str, check: str) -> dict:
    """Run a saved diagnostic check against the case (by id or exact name; see list_saved_checks).
    The result lands in the history as evidence."""
    from .models import DiagnosticRule
    _user()  # before the lookup, so an unauthenticated caller can't probe check names
    rule = (DiagnosticRule.objects.filter(pk=int(check)).first() if str(check).isdigit()
            else DiagnosticRule.objects.filter(name=check).first())
    if rule is None:
        return {"error": f"no saved check {check!r}; see list_saved_checks"}
    return _workspace(number, "query", {"rule": rule.pk})


@_tool
def attach_evidence(number: str, filename: str, content_base64: str, description: str = "") -> dict:
    """Attach a file (PNG, JPEG, WebP, PDF or plain text, up to 5 MB) as evidence, base64-encoded."""
    import base64
    import binascii

    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.utils.datastructures import MultiValueDict
    _user()
    try:
        content = base64.b64decode(content_base64, validate=True)
    except binascii.Error:
        return {"error": "content_base64 is not valid base64"}
    upload = SimpleUploadedFile(filename, content)
    return _workspace(number, "attachment", {"description": description}, MultiValueDict({"file": [upload]}))


@_tool
def conclude(number: str, verdict: str, confidence: str, reason: str) -> dict:
    """Record the assessment's conclusion. verdict: degraded | no_issue | unknown. confidence:
    high | medium | low | unknown. A verdict other than unknown needs evidence first."""
    return _workspace(number, "conclusion", {"verdict": verdict, "confidence": confidence, "reason": reason})


@_tool
def monitor(number: str, reason: str) -> dict:
    """Keep assessing: not enough to promote or close yet. Rechecks follow the policy."""
    return _workspace(number, "monitor", {"reason": reason})


@_tool
def close_no_issue(number: str, reason: str) -> dict:
    """Close the case with no customer impact. Needs a no_issue conclusion first."""
    return _workspace(number, "no_issue", {"reason": reason})


@_tool
def promote(number: str, reason: str, policy_reason: str = "") -> dict:
    """Promote the case to the incident stage: same case and history, the incident clock and paging
    start now. Needs a degraded conclusion with evidence, or an explicit policy_reason."""
    return _workspace(number, "promote", {"reason": reason, "policy_reason": policy_reason})


@_tool
def set_severity(number: str, severity: str, impact: str, reason: str) -> dict:
    """Classify severity (P1-P4) and customer impact (unknown | none | low | moderate | high)."""
    return _workspace(number, "context", {"severity": severity, "impact": impact, "reason": reason})


@_tool
def answer_case(number: str, reason: str, responsibility: str = "", impact: str = "", fault_domain: str = "") -> dict:
    """Record the answer (ADR-085): whose problem it is (responsibility: internal | vendor | client), how
    many it touches (impact: none | low | moderate | high, on this deployment's scale, see get_report's
    impact_scale) and what kind (fault_domain: software | environment). Blank leaves a part as it is.
    Impact none is a complete answer alone. The first complete answer is timed and later graded part by part."""
    return _workspace(number, "answer", {"responsibility": responsibility, "impact": impact,
                                         "fault_domain": fault_domain, "reason": reason})


@_tool
def decide_route(number: str, route_id: str, decision: str, summary: str = "", body: str = "",
                 expected_version: int = 0) -> dict:
    """Decide one of the answer's routes (ADR-086; get_case lists them under `routes`): decision=send does
    it now, cancel drops it, edit changes its summary or body while its timer keeps running. A draft
    nobody decides is done when its timer runs out. expected_version is the version you saw; a route
    changed since is refused."""
    return _workspace(number, "route", {"route": route_id, "decision": decision, "summary": summary, "body": body,
                                        "expected_version": expected_version or ""})


@_tool
def lift_telemetry(number: str, service: str, decision: str = "lift", reason: str = "") -> dict:
    """Lift or restore a service's telemetry quiet mode for the case (ADR-088; get_case lists the lifts
    under `telemetry_lifts`). decision=lift switches the service's quiet-mode flag to its lifted value
    (say, debug logs) now, while the case is open, up to a time limit; decision=restore puts it back.
    Watch also does both on its own for the case's services. This is safe and reversible, so it needs
    no draft (ADR-087)."""
    return _workspace(number, "telemetry", {"service": service, "decision": decision, "reason": reason})


@_tool
def take_ownership(number: str, reason: str) -> dict:
    """Make yourself the case's owner."""
    return _workspace(number, "claim", {"reason": reason})


@_tool
def retry(number: str, what: str, reason: str) -> dict:
    """Retry what failed: what=automation (a failed automated assessment) or what=engine (an
    escalation engine that didn't start)."""
    _user()
    if what not in ("automation", "engine"):
        return {"error": "what must be automation or engine"}
    return _workspace(number, f"retry_{what}", {"reason": reason})


@_tool
def record_action(number: str, kind: str, body: str) -> dict:
    """Record what you're doing or deciding. kind: hypothesis | decision | operational_action |
    mitigation | recovery | bridge_opened."""
    return _workspace(number, "operation", {"kind": kind, "body": body})


@_tool
def list_communications(number: str) -> list[dict] | dict:
    """The case's communications (customer and stakeholder updates) with state and revision."""
    from . import operations_api
    _user()
    case = _get(number)
    if case is None:
        return {"error": f"no case {number!r}"}
    return [operations_api.communication_json(c) for c in case.communications.prefetch_related("revisions").order_by("created_at")]


@_tool
def draft_communication(number: str, recipients: str, subject: str = "", body: str = "",
                        purpose: str = "update", auto_send: bool = False, verify: str = "") -> dict:
    """Draft a communication. Subject and body default to Watch's drafted text. It enters a human
    review window; auto_send authorizes delivery when the window expires. verify=impact or recovery
    asks the customer's feed (a feed:<name> recipient) to check their own systems and answer."""
    payload = {"recipients": recipients, "purpose": purpose, "auto_send": auto_send, "verify": verify}
    payload.update({k: v for k, v in (("subject", subject), ("body", body)) if v})
    return _workspace(number, "email", payload)


@_tool
def get_communication(id: str) -> dict:
    """One communication in full: its current subject, body, recipients, any verification request,
    state and deadlines, and every revision. Read a draft here before you edit, send or suppress it."""
    from . import operations_api
    from .models import Communication
    _user()
    row = Communication.objects.select_related("case").filter(pk=feed._uuid(id)).first()
    if row is None:
        return {"error": f"no communication {id!r}"}
    return operations_api.communication_json(row, revisions=True)


def _communication(id: str, name: str, data: dict, expected_version: int = 0) -> dict:
    """`expected_version` is the revision the person read (as the API's and `wt`'s): a draft changed since
    is refused instead of acted on. 0 means the current one."""
    from . import operations_api
    from .models import Communication
    user = _user()
    row = Communication.objects.select_related("case").filter(pk=feed._uuid(id)).first()
    if row is None:
        return {"error": f"no communication {id!r}"}
    data = {"expected_version": expected_version or row.revision, **data}
    code, body = operations_api.perform_communication(user, row, name, data)
    if code != 200:
        return {"error": body["detail"], **({"fields": body["errors"]} if body.get("errors") else {})}
    return {"communication": body, "next": _next_steps(row.case)}


@_tool
def edit_communication(id: str, subject: str, body: str, recipients: str, verify: str | None = None,
                       expected_version: int = 0) -> dict:
    """Save a new revision of a communication; its deadlines don't move. verify (impact, recovery or
    empty) changes the request to the customer's feed; leave it out to keep the current one.
    expected_version: the revision the person read; if it has changed since, the edit is refused."""
    data = {"subject": subject, "body": body, "recipients": recipients}
    if verify is not None:
        data["verify"] = verify
    return _communication(id, "edit", data, expected_version)


@_tool
def send_communication(id: str, expected_version: int = 0) -> dict:
    """Send the current revision now. expected_version: the revision the person read (a card's "Send it
    now" names it); if the draft has changed since, nothing is sent and the newer version is reported."""
    return _communication(id, "send", {}, expected_version)


@_tool
def suppress_communication(id: str, reason: str, expected_version: int = 0) -> dict:
    """Don't send this communication; the reason is recorded. expected_version: the revision the person
    read; if it has changed since, the suppression is refused."""
    return _communication(id, "suppress", {"reason": reason}, expected_version)


@_tool
def list_subject_areas() -> list[dict]:
    """Specialist subject areas and their members, for engage_specialist."""
    from .models import SubjectArea
    _user()
    return [{"id": a.pk, "name": a.name, "members": [m.username for m in a.members.all()]}
            for a in SubjectArea.objects.prefetch_related("members").order_by("name")]


@_tool
def engage_specialist(number: str, reason: str, specialist: str = "", area: str = "") -> dict:
    """Page a specialist for knowledge, not authority: a named person (username) or a subject area
    (id or name). The tier and its clock don't change."""
    from .models import SubjectArea
    _user()
    payload = {"reason": reason}
    if specialist:
        payload["target"] = specialist
    if area:
        found = (SubjectArea.objects.filter(pk=int(area)).first() if str(area).isdigit()
                 else SubjectArea.objects.filter(name=area).first())
        if found is None:
            return {"error": f"no subject area {area!r}; see list_subject_areas"}
        payload["area"] = found.pk
    return _workspace(number, "engage", payload)


@_tool
def respond_to_engagement(id: str, action: str, body: str = "") -> dict:
    """As the paged specialist: action=ack, then action=complete with what you did (body)."""
    from . import operations, operations_api
    from .models import SmeEngagement
    user = _user()
    if not SmeEngagement.objects.filter(pk=id).exists():
        return {"error": f"no engagement {id!r}"}
    try:
        operations.respond_engagement(id, user=user, action=action, body=body)
    except (PermissionError, ValueError) as exc:
        return {"error": str(exc)}
    return {"engagement": operations_api.engagement_json(SmeEngagement.objects.get(pk=id))}


def _rca_step(number, step) -> dict:
    """Run one RCA review step (#79) as the calling user; answer with the RCA as it now stands."""
    from . import rca, rca_ai
    user = _user()
    case = _get(number)
    if case is None:
        return {"error": f"no case {number!r}"}
    try:
        result = step(case, user)
    except rca.RcaBlocked as exc:
        return {"error": str(exc), "blocking": exc.blocking}
    except rca_ai.DraftError as exc:
        return {"error": f"AI draft failed: {exc}"}
    except (PermissionError, ValueError) as exc:
        return {"error": str(exc)}
    out = rca.state(case)
    out.pop("markdown")
    return {**(result if isinstance(result, dict) else {}), "rca": out, "next": _next_steps(case)}


@_tool
def get_rca(number: str) -> dict:
    """The case's RCA: each section with its review state (empty, ai_draft "check it", drafted,
    changes_requested, approved), text, AI draft and comments; what blocks finalizing; the review
    deadlines; curated evidence; corrective actions; and the markdown."""
    from . import operations_api
    _user()
    case = _get(number)
    if case is None:
        return {"error": f"no case {number!r}"}
    return {**operations_api.rca_json(case),
            "corrective_actions": [operations_api.remediation_json(t) for t in case.remediations.all()],
            "next": _next_steps(case)}


@_tool
def draft_rca(number: str) -> dict:
    """Ask the AI to draft every RCA section that's still empty. Drafts wait as "check it" until
    someone applies them (apply_rca_drafts). T2 or T3."""
    from . import rca
    return _rca_step(number, lambda c, u: {"drafted": rca.draft(c, user=u)})


@_tool
def apply_rca_drafts(number: str, sections: list[str] | str = "all") -> dict:
    """Accept AI drafts as the sections' text: a list of section keys, or "all". Says what it
    applied and what it skipped, and why."""
    from . import rca
    return _rca_step(number, lambda c, u: rca.apply(c, sections, user=u))


@_tool
def edit_rca_section(number: str, section: str, body: str) -> dict:
    """Write one RCA section (summary, impact, timeline, root_cause, five_whys, contributing_factors,
    detection_gaps, escalation_audit, defect_classification, corrective_actions). Editing an approved
    section sends it back for T3 approval."""
    from . import rca
    return _rca_step(number, lambda c, u: rca.edit(c, section, user=u, body=body))


@_tool
def update_rca(number: str, summary: str = "", impact: str = "", root_cause: str = "",
               contributing_factors: str = "", detection_gaps: str = "") -> dict:
    """Write several RCA sections at once; only the sections you pass change."""
    from . import rca
    given = {"summary": summary, "impact": impact, "root_cause": root_cause,
             "contributing_factors": contributing_factors, "detection_gaps": detection_gaps}

    def step(case, user):
        for key, body in given.items():
            if body:
                rca.edit(case, key, user=user, body=body)
    return _rca_step(number, step)


@_tool
def comment_rca_section(number: str, section: str, body: str) -> dict:
    """Comment on an RCA section."""
    from . import rca
    return _rca_step(number, lambda c, u: rca.comment(c, section, user=u, body=body))


@_tool
def approve_rca_sections(number: str, sections: list[str] | str = "all") -> dict:
    """T3 approves drafted sections: a list of keys, or "all" ("approve everything that's ready").
    Says what it approved and what it skipped, and why."""
    from . import rca
    return _rca_step(number, lambda c, u: rca.approve(c, sections, user=u))


@_tool
def request_rca_changes(number: str, section: str, body: str) -> dict:
    """T3 sends a section back with what needs to change."""
    from . import rca
    return _rca_step(number, lambda c, u: rca.request_changes(c, section, user=u, body=body))


@_tool
def send_rca_to_t3(number: str) -> dict:
    """Mark the RCA ready for T3's review."""
    from . import rca
    return _rca_step(number, lambda c, u: rca.send_to_t3(c, user=u))


@_tool
def finalize_rca(number: str) -> dict:
    """T3 makes the RCA final: every section approved and the incident resolved. Closes the case.
    If something blocks it, the reply lists which sections."""
    from . import rca
    return _rca_step(number, lambda c, u: rca.finalize(c, user=u))


@_tool
def record_legal_clearance(number: str, note: str) -> dict:
    """Record that legal cleared the partner version (T3 or an admin; the RCA must be final)."""
    from . import rca
    return _rca_step(number, lambda c, u: rca.clear_legal(c, user=u, note=note))


@_tool
def export_rca(number: str, version: str = "internal") -> dict:
    """The RCA as a PDF, base64-encoded: internal (everything) or external (the partner version:
    plain language, no names, escalation audit or five whys; needs final + legal clearance). Recorded
    in the case history."""
    import base64

    from . import rca
    def step(case, user):
        filename, pdf = rca.export(case, version, user=user)
        return {"filename": filename, "pdf_base64": base64.b64encode(pdf).decode()}
    return _rca_step(number, step)


@_tool
def curate_rca(number: str, event: int, section: str, note: str = "", remove: bool = False) -> dict:
    """Select a history entry (by id, from get_case) as RCA evidence for a section: detection |
    impact | escalation | decision | mitigation | recovery | communication | root_cause."""
    return _workspace(number, "curate", {"event": event, "section": section, "note": note, "remove": remove})


@_tool
def add_corrective_action(number: str, title: str, owner: str, due_date: str) -> dict:
    """Add a corrective action with an owner (username) and a due date (YYYY-MM-DD)."""
    return _workspace(number, "remediation", {"title": title, "owner": owner, "due_date": due_date})


@_tool
def update_corrective_action(id: str, state: str, verification: str = "") -> dict:
    """Move a corrective action: open | in_progress | done (done needs how it was verified)."""
    from . import operations, operations_api
    from .models import RemediationTask
    user = _user()
    if not RemediationTask.objects.filter(pk=id).exists():
        return {"error": f"no corrective action {id!r}"}
    try:
        operations.update_remediation(id, user=user, state=state, verification=verification)
    except (PermissionError, ValueError) as exc:
        return {"error": str(exc)}
    return {"corrective_action": operations_api.remediation_json(RemediationTask.objects.get(pk=id))}


@_tool
def link_cases(number: str, other: str, kind: str = "relates_to") -> dict:
    """Link a case to another case or a problem (CASE-… / PRB-…). kind: relates_to | caused_by |
    duplicate_of | blocks."""
    user = _user()
    case, target = _get(number), services.record_for_number(other)
    if case is None or target is None:
        return {"error": f"no record {number if case is None else other!r}"}
    link, created = services.link_records(case, target, kind=kind, actor=user.username)
    if link is None:
        return {"error": "a record can't be linked to itself"}
    return {"linked": created, "links": services.links_json(case)}


@_tool
def get_timers() -> dict:
    """Every deadline Watch keeps (#77): its stage, what fires when it runs out, and its value in
    highway and race mode, plus the current mode. Changing timers is an admin task in the UI or API."""
    from . import modes, timers
    _user()
    return {"mode": str(modes.current_mode()), "timers": timers.catalog()}


# --- status feeds (ADR-078): the one tool a `wf_` feed subscriber may call ---

@_tool
def list_status_updates(after: int = 0, limit: int = 50) -> dict:
    """For status-feed subscribers (a `wf_` key): the updates sent to your feed, oldest first, after
    the cursor `after` (0 = from the start). Each has the case number, service, kind (initial,
    update, resolved), subject, body and sent time. Pass back `next` to get only newer ones. An
    update with a `request` asks you to check your own systems and answer with answer_request."""
    subscriber = _feed_principal()
    if subscriber is None:
        return {"error": "list_status_updates is for status-feed subscribers; connect with your feed's wf_ key."}
    try:
        return feed.updates_for(subscriber, after, limit)
    except ValueError as exc:
        return {"error": str(exc)}


def _feed_principal() -> FeedSubscriber | None:
    subscriber_id = _feed_subscriber.get()
    return FeedSubscriber.objects.filter(pk=subscriber_id, active=True).first() if subscriber_id else None


def _feed_reply(act) -> dict:
    subscriber = _feed_principal()
    if subscriber is None:
        return {"error": "This tool is for status-feed subscribers; connect with your feed's wf_ key."}
    try:
        reply = act(subscriber)
    except (LookupError, ValueError) as exc:
        return {"error": str(exc)}
    return feed.reply_json(reply)


@_tool
def answer_request(request_id: str, verdict: str, details: str = "") -> dict:
    """For status-feed subscribers: answer a verification request from an update on your feed (its
    `request.request_id`). Check your own systems first. For an impact check answer affected or
    not_affected; for a recovery check answer recovered or still_affected. In details, say what you
    saw (error rates, affected users, what still isn't working). A later answer supersedes yours."""
    return _feed_reply(lambda sub: feed.answer(sub, request_id, verdict, details))


@_tool
def send_message(case: str, body: str) -> dict:
    """For status-feed subscribers: send the Watch team a message on a case from your feed (e.g.
    CASE-0000-0042): something you've noticed, more detail, or a question. A person on the Watch
    team reviews any reply before it reaches your feed."""
    return _feed_reply(lambda sub: feed.message(sub, case, body))


# --- the rest of the API's reads and settings, so MCP has parity (ADR-080) ---

@_tool
def whoami() -> dict:
    """Who you are on Watch: username, the tiers you hold, whether you're staff."""
    from .api_common import me_json
    return me_json(_user())


@_tool
def list_pending_reviews() -> list[dict]:
    """Drafts waiting for a person across open cases, soonest review deadline first, with who drafted each
    (ai_drafted for the assistant's). Watch keeps the clock: read one with get_communication, then edit,
    send or suppress it before its review_deadline."""
    from . import operations_api
    _user()
    return operations_api.pending_reviews_json()


@_tool
def list_outbox() -> list[dict]:
    """The latest delivered communications (the outbox): case, subject, recipients, version, when."""
    from . import operations_api
    _user()
    return operations_api.outbox_json()


@_tool
def get_report(days: int = 30, customer: str = "", service: str = "", supplier: str = "", severity: str = "",
               examples: bool = False) -> dict:
    """The reporting summary over the last `days` (1-365): assessments, incidents and outcomes, narrowed
    by customer, service, supplier or severity; examples=true adds example cases."""
    from . import operations_api
    _user()
    return operations_api.report_json(days, examples, customer=customer, service=service, supplier=supplier,
                                      severity=severity)


@_tool
def set_timer(key: str, highway_seconds: int, race_seconds: int, reason: str) -> dict:
    """Admins only: change a timer's highway and race values (see get_timers), with a reason everyone sees."""
    from . import operations_api
    return operations_api.set_timer(_user(), key, highway_seconds, race_seconds, reason)


@_tool
def list_heartbeats() -> list[dict]:
    """Monitoring sources Watch watches for silence, and their state (ok, waiting, silent)."""
    from .assessment_api import heartbeats_json
    _user()
    return heartbeats_json()


@_tool
def get_environment_status(env: str) -> dict:
    """An environment's latest ops status (ADR-028), e.g. env=staging."""
    from .views import env_status_json
    _user()
    return env_status_json(env) or {"error": f"no status for environment {env!r}"}


@_tool
def list_environment_digests(env: str, special: str = "") -> list[dict]:
    """An environment's ops digests, newest first (at most 50); special=true or false narrows them."""
    from .views import env_digests_json
    _user()
    return env_digests_json(env, special or None)


# Every case life-cycle action and the tool that does it (ADR-068). The contract test fails when an
# action exists without a tool here.
LIFECYCLE_TOOLS = {
    "workspace": {
        "comment": "add_note", "evidence": "add_evidence", "conclusion": "conclude", "monitor": "monitor",
        "no_issue": "close_no_issue", "promote": "promote", "retry_automation": "retry",
        "retry_engine": "retry", "email": "draft_communication", "operation": "record_action",
        "attachment": "attach_evidence", "query": "run_check", "engage": "engage_specialist",
        "curate": "curate_rca", "rca": "update_rca", "remediation": "add_corrective_action",
        "context": "set_severity", "claim": "take_ownership", "answer": "answer_case", "route": "decide_route", "telemetry": "lift_telemetry",
    },
    "case": {"create": "open_case", "ack": "acknowledge", "escalate": "escalate", "resolve": "resolve",
             "review": "mark_for_review", "rca": "get_rca", "communications": "list_communications",
             "rca_section": "edit_rca_section", "rca_comment": "comment_rca_section",
             "rca_request_changes": "request_rca_changes", "rca_draft": "draft_rca",
             "rca_apply": "apply_rca_drafts", "rca_approve": "approve_rca_sections", "rca_send": "send_rca_to_t3",
             "rca_finalize": "finalize_rca", "rca_legal_clearance": "record_legal_clearance",
             "rca_export": "export_rca", "escalation_record": "get_escalation_record",
             "escalation_grades": "record_escalation_grade",
             "history": "get_case", "retrieve": "get_case", "list": "list_cases", "links": "link_cases",
             "engagements": "get_case", "remediations": "get_rca",
             "actions": "the workspace tools above"},
    "communication": {"edit": "edit_communication", "send": "send_communication",
                      "suppress": "suppress_communication"},
    "other": {"engagement_respond": "respond_to_engagement", "remediation_update": "update_corrective_action",
              "link": "link_cases"},
    "mode": {"status": "get_operating_mode", "switch": "switch_mode", "still_racing": "keep_racing",
             "dismiss": "dismiss_race_suggestion"},
    "autonomy": {"status": "get_triage_autonomy", "clear": "clear_autonomy_override"},
}


# --- escalation correctness (ADR-050): a stored prompt guides a person + AI review session ---

@mcp.prompt(name="grade_escalations", description="Review how a resolved incident was escalated, with the person, and record the grades you agree on.")
def grade_escalations_prompt(case_number: str = "") -> str:
    from . import grading
    text = grading.prompt()
    return text + (f"\n\nStart with {case_number}." if case_number else "")


@_tool
def get_escalation_record(number: str) -> dict:
    """Everything needed to grade a resolved incident's escalations (ADR-050): each tier exit with who
    did it, the stated reason, time in tier vs the tier limit and the measured timing (on_time, late,
    unattended); the resolve reason and the tier that fixed it; triage decisions; any grades so far.
    Follow the `grade_escalations` prompt."""
    from . import grading
    _user()
    case = _get(number)
    return grading.record(case) if case else {"error": f"no case {number!r}"}


@_tool
def record_escalation_grade(number: str, subject: str, subject_id: str, grade: str, justification: str,
                            assisted_by: str = "") -> dict:
    """Record a judgment grade the person agreed to. subject=escalation (subject_id = the exit's id;
    grade warranted | premature | undetermined), triage (subject_id = the decision's id; grade
    correct | missed | undetermined) or answer (subject_id = responsibility | impact | fault_domain, one
    part of the first answer; grade correct | missed | undetermined). One-line justification citing the
    record. assisted_by names the AI model in the session. T2 or T3; escalations and triage once resolved,
    the answer once the case is closed or in review. Append-only: a new grade replaces the old in reports."""
    from . import grading
    user = _user()
    case = _get(number)
    if case is None:
        return {"error": f"no case {number!r}"}
    try:
        grading.record_grade(case, user=user, subject=subject, subject_id=subject_id, grade=grade,
                             justification=justification, assisted_by=assisted_by)
    except (PermissionError, ValueError) as exc:
        return {"error": str(exc)}
    return grading.record(case)


# --- triage autonomy (ADR-076): earned from grades, narrowed at once on a costly miss ---

@_tool
def get_triage_autonomy() -> dict:
    """The triage assistant's record per matrix entry (verdict, cell, mode) over the last 30 days:
    graded decisions, accuracy, costly misses, whether the eval baseline matches its model and prompt.
    Also widening proposals (a person enacts them as a matrix PR) and active overrides (automatic
    narrowings, which a T3 may clear)."""
    from . import autonomy
    _user()
    return autonomy.status()


@_tool
def clear_autonomy_override(override_id: str, reason: str) -> dict:
    """T3 only: hand the assistant its matrix action back in one entry, with a reason."""
    from . import autonomy
    user = _user()
    try:
        autonomy.clear(user, override_id, reason)
    except (PermissionError, ValueError) as exc:
        return {"error": str(exc)}
    return autonomy.status()


# --- hooks (ADR-073): signed webhooks on case life-cycle events; admins manage them ---

@_tool
def list_hooks() -> dict:
    """Active hooks (their URLs, events and case filters; never secrets), recent deliveries, and the
    catalog of events a hook can subscribe to."""
    from . import hooks
    from .models import WebhookSubscription
    _user()
    return {"hooks": [hooks.as_dict(h, deliveries=5) for h in WebhookSubscription.objects.filter(active=True)],
            "events": hooks.EVENTS, "filter_fields": list(hooks.FILTER_FIELDS)}


@_tool
def add_hook(url: str, secret: str, events: list[str] | None = None, filters: dict | None = None,
             description: str = "") -> dict:
    """Add a hook (admins only): POST the chosen events (none = all) to url, HMAC-signed with secret,
    only for cases matching filters, e.g. {"source": ["sumo"], "severity": ["P1", "P2"]}. Hooks react;
    they never change the case."""
    from . import hooks
    try:
        return hooks.as_dict(hooks.create(_user(), url=url, secret=secret, events=events, filters=filters,
                                          description=description))
    except (PermissionError, ValueError) as exc:
        return {"error": str(exc)}


@_tool
def remove_hook(hook_id: str) -> dict:
    """Remove a hook (admins only). Its delivery log stays."""
    from . import hooks
    try:
        return {"removed": hooks.remove(_user(), hook_id)}
    except (PermissionError, ValueError) as exc:
        return {"error": str(exc)}


# --- tools: the T2 digest (ADR-051 §6) ---

@_tool
def get_t2_digest() -> dict:
    """The latest T2 digest: open T2 incidents, which moved in the last hour and which stalled."""
    from .models import TierDigest
    _user()
    digest = TierDigest.objects.select_related("recipient").first()
    if digest is None:
        return {"digest": None}
    return {"digest": {"created_at": digest.created_at.isoformat(), "body": digest.body, "cases": digest.cases,
                       "recipient": digest.recipient.username if digest.recipient else None}}


# --- tools: operating mode (ADR-053: T2 or T3 switches, with a reason; the AI only suggests) ---

def _mode_step(fn) -> dict:
    from . import modes
    _user()
    try:
        fn(_user())
    except (PermissionError, ValueError) as exc:
        return {"error": str(exc)}
    return modes.status()


@_tool
def switch_mode(mode: str, reason: str) -> dict:
    """Switch the operating mode: mode=race (a release or other high-risk window; deadlines tighten)
    or mode=highway (the all-clear). T2 or T3, with a reason everyone sees. Starting race mode
    accepts an open AI suggestion."""
    from . import modes
    return _mode_step(lambda user: modes.switch(user, mode, reason))


@_tool
def keep_racing() -> dict:
    """Answer the "still racing?" prompt: stay in race mode and be asked again later."""
    from . import modes
    return _mode_step(lambda user: modes.still_racing(user))


@_tool
def dismiss_race_suggestion(suggestion_id: str, reason: str) -> dict:
    """Dismiss the AI's race-mode suggestion, with why (it grades the suggestion)."""
    from . import modes
    return _mode_step(lambda user: modes.dismiss(user, suggestion_id, reason))


# --- tools: maintenance windows (ADR-064: scoped, not a mode; any responder plans or ends one) ---

def _maintenance_step(fn) -> dict:
    from . import maintenance, operations_api
    try:
        window = fn(_user())
    except maintenance.PlanError as exc:
        return {"error": str(exc), "fields": exc.errors}
    except (PermissionError, LookupError, ValueError) as exc:
        return {"error": str(exc)}
    return operations_api._window_json(window)


@_tool
def list_maintenance() -> list:
    """Maintenance windows in effect now or still to come, soonest first."""
    from . import maintenance, operations_api
    _user()
    return [operations_api._window_json(w) for w in maintenance.current()]


@_tool
def plan_maintenance(ends_at: str, reason: str, supplier: str = "", customer: str = "",
                     service: str = "", starts_at: str = "") -> dict:
    """Plan a maintenance window for a third party's planned work: signals in scope still arrive,
    but automatic promotion waits until it ends. Name the supplier (covers everything depending on
    it) or customer; service narrows it. Our own planned work is race mode, not a window.
    Times are ISO 8601; starts_at defaults to now; at most seven days."""
    from . import maintenance
    data = {"ends_at": ends_at, "reason": reason, "supplier": supplier, "customer": customer,
            "service": service, "starts_at": starts_at}
    return _maintenance_step(lambda user: maintenance.plan(user, data))


@_tool
def end_maintenance(window_id: int) -> dict:
    """End a maintenance window now (or cancel one that hasn't started). Assessments it was holding
    are rechecked right away."""
    from . import maintenance
    return _maintenance_step(lambda user: maintenance.end(user, window_id))


# --- auth middleware + app ---

def _bearer_from_scope(scope: dict) -> str:
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            header = value.decode("latin-1")
            if header.lower().startswith("bearer "):
                return header[7:].strip()
    return ""


def _resolve_bearer_sync(token: str):
    """A `wf_` key resolves to a feed subscriber (ADR-078); either user credential form resolves to
    a user (shared with the API, ADR-056)."""
    if token.startswith("wf_"):
        return apikeys.subscriber_for_feed_key(token)
    return authentication.resolve_user_bearer(token)


# thread_sensitive: the auth lookup shares the main sync thread (fast, and keeps sqlite tests
# from cross-thread lock errors); tool bodies run via sync_to_async regardless.
_resolve_bearer = sync_to_async(_resolve_bearer_sync, thread_sensitive=True)


async def _send_unauthorized(send) -> None:
    meta = f"{settings.MCP_PUBLIC_BASE_URL.rstrip('/')}/.well-known/oauth-protected-resource"
    await send({
        "type": "http.response.start",
        "status": 401,
        "headers": [
            (b"content-type", b"application/json"),
            (b"www-authenticate", f'Bearer resource_metadata="{meta}"'.encode("latin-1")),
        ],
    })
    await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})


async def _send_json(send, payload: bytes) -> None:
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [(b"content-type", b"application/json")],
    })
    await send({"type": "http.response.body", "body": payload})


class AuthMiddleware:
    """Pure-ASGI bearer gate (kept pure so SSE streaming isn't buffered — conduct's pattern).
    Also serves the RFC 9728 protected-resource metadata on this origin, since discovery
    starts at the resource server."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["path"].rstrip("/") == "/.well-known/oauth-protected-resource":
            import json
            meta = oauth.protected_resource_metadata(
                settings.MCP_PUBLIC_BASE_URL, settings.WATCH_PUBLIC_BASE_URL
            )
            await _send_json(send, json.dumps(meta).encode())
            return

        principal = await _resolve_bearer(_bearer_from_scope(scope))
        if principal is None:
            await _send_unauthorized(send)
            return
        is_feed = isinstance(principal, FeedSubscriber)
        # Set both, every request: exactly one principal, never one inherited from an outer context.
        user_reset = _principal.set(None if is_feed else principal.pk)
        feed_reset = _feed_subscriber.set(principal.pk if is_feed else None)
        try:
            await self.app(scope, receive, send)
        finally:
            _feed_subscriber.reset(feed_reset)
            _principal.reset(user_reset)


def build_mcp_app():
    """The ASGI app `manage.py mcp` serves: MCPServer's streamable-HTTP transport (at /mcp)
    behind the bearer gate, plus resource-metadata discovery."""
    return AuthMiddleware(mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=False,
        transport_security=_transport_security(),
    ))
