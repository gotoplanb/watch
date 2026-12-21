"""The assessment workspace over the API (ADR-056), so `wt` can drive everything the browser can.

Workspace actions reuse the UI's own forms and handlers (`operations_ui.WORKSPACE_ACTIONS`), so the
API and the page cannot drift: same validation, same permissions, same history events. Callers send
plain field names (`{"body": "…"}`); the form prefix is added here. Users are accepted by username
where a form expects a user (`target`, `owner`).
"""
from types import SimpleNamespace

from django import forms
from django.contrib.auth.models import User
from django.db import transaction
from django.http import QueryDict
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.datastructures import MultiValueDict
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from . import assessments, communications, operations, reporting, services, timers
from .models import (
    Communication,
    DiagnosticRule,
    OutboxMessage,
    RemediationTask,
    SmeEngagement,
    SubjectArea,
)
from .operations_forms import RevisionForm
from .operations_ui import (
    PARTICIPANT_ACTIONS,
    WORKSPACE_ACTIONS,
    _can_manage_case,
    _forms,
    participates,
)
from .permissions import user_tier_rank

USER_FIELDS = {"target", "owner"}
COMMUNICATION_ACTIONS = {"edit", "send", "suppress"}


# --- serialization -------------------------------------------------------------------------------

def _iso(value):
    return value.isoformat() if value else None


def events_json(rows) -> list[dict]:
    rows = list(rows)
    names = services.actor_labels(row.actor for row in rows)
    return [{"id": e.pk, "kind": e.kind, "actor": e.actor, "actor_name": names.get(e.actor, e.actor),
             "body": e.body, "data": e.data, "occurred_at": _iso(e.occurred_at),
             "recorded_at": _iso(e.recorded_at)} for e in rows]


def communication_json(c: Communication, revisions=False) -> dict:
    current = c.current
    out = {"id": str(c.id), "case": c.case.number, "purpose": c.purpose,
           "state": c.state, "revision": c.revision, "auto_send": c.auto_send,
           "subject": current.subject, "recipients": current.recipients, "verify": current.verify,
           "review_deadline": _iso(c.review_deadline), "sla_deadline": _iso(c.sla_deadline),
           "sent_at": _iso(c.sent_at), "sent_by": c.sent_by, "is_automatic": c.is_automatic,
           "suppression_reason": c.suppression_reason}
    if revisions:
        out["body"] = current.body
        out["revisions"] = [{"version": r.version, "subject": r.subject, "body": r.body,
                             "recipients": r.recipients, "actor": r.actor,
                             "auto_send_approved": r.auto_send_approved, "verify": r.verify,
                             "created_at": _iso(r.created_at)} for r in c.revisions.all()]
    return out


def engagement_json(e: SmeEngagement) -> dict:
    return {"id": str(e.id), "case": e.case.number, "state": e.state,
            "target": e.target.username if e.target else None,
            "area": e.area.name if e.area else None, "requested_by": e.requested_by.username,
            "reason": e.reason, "evidence": [ev.pk for ev in e.evidence.all()],
            "paged_at": _iso(e.paged_at), "ack_deadline": _iso(e.ack_deadline),
            "acknowledged_at": _iso(e.acknowledged_at),
            "acknowledged_by": e.acknowledged_by.username if e.acknowledged_by else None,
            "completed_at": _iso(e.completed_at), "action": e.action}


def remediation_json(t: RemediationTask) -> dict:
    return {"id": str(t.id), "case": t.case.number, "title": t.title,
            "owner": t.owner.username, "due_date": _iso(t.due_date), "state": t.state,
            "verification": t.verification, "completed_at": _iso(t.completed_at)}


def rca_json(row) -> dict:
    """The RCA review state (#79): sections, approvals, blockers, deadlines, and the markdown."""
    from . import rca
    return rca.state(row)


# --- workspace actions ---------------------------------------------------------------------------

def _username_to_pk(value):
    text = str(value)
    if text.isdigit():
        return text
    user = User.objects.filter(username=text).first()
    return str(user.pk) if user else text  # unknown names fail form validation as usual


def _scalar(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def prefixed(prefix: str, data, files=None) -> tuple[QueryDict, MultiValueDict]:
    """Plain API fields → the prefixed form data the UI posts (`body` → `comment-body`)."""
    out = QueryDict(mutable=True)
    items = data.lists() if hasattr(data, "lists") else data.items()
    for key, value in items:
        values = value if isinstance(value, list) else [value]
        if key in USER_FIELDS:
            values = [_username_to_pk(v) for v in values]
        out.setlist(f"{prefix}-{key}", [_scalar(v) for v in values if v is not None])
    upload = MultiValueDict()
    for key in (files or {}):
        upload.setlist(f"{prefix}-{key}", files.getlist(key))
    return out, upload


def with_page_defaults(unbound, payload):
    """Fill fields the caller left out with what the page pre-fills (initial values: review windows,
    the drafted email text, a fresh engagement request id, a select's first option). Checkboxes and files stay as sent:
    an unticked box and no upload are real answers."""
    for name, field in unbound.fields.items():
        if name in payload or isinstance(field, (forms.BooleanField, forms.FileField)):
            continue
        initial = unbound[name].initial
        if initial in (None, "") and type(field) is forms.ChoiceField and field.choices:
            initial = field.choices[0][0]  # a <select> shows its first option
        if initial not in (None, ""):
            payload[name] = initial
    return payload


def _error(message, code, **extra):
    return Response({"detail": message, **extra}, status=code)


def _classify(exc):
    """The domain's exceptions as (HTTP status, message), the same mapping the UI uses."""
    if isinstance(exc, PermissionError):
        return status.HTTP_403_FORBIDDEN, str(exc)
    if isinstance(exc, assessments.AssessmentConflict):
        return status.HTTP_409_CONFLICT, str(exc)
    if isinstance(exc, ValueError):
        return status.HTTP_400_BAD_REQUEST, str(exc)
    raise exc


def _guarded(fn):
    """Map the domain's exceptions to HTTP, as the UI does."""
    try:
        return fn()
    except (PermissionError, ValueError) as exc:
        code, message = _classify(exc)
        return _error(message, code)


def perform_action(user, row, name, payload, files=None) -> tuple[int, dict]:
    """One workspace action for any caller (API, MCP): the page's own form and handler, so the
    rules can't drift. `payload` uses plain field names. Returns (HTTP status, body); the body
    lists the history entries the action added."""
    if name not in WORKSPACE_ACTIONS:
        return status.HTTP_400_BAD_REQUEST, {
            "detail": f"Unknown action {name!r}; choose one of: {', '.join(sorted(WORKSPACE_ACTIONS))}."}
    can_participate = name in PARTICIPANT_ACTIONS and participates(row, user)
    if not (_can_manage_case(user, row) or can_participate):
        return status.HTTP_403_FORBIDDEN, {"detail": "Your responder role does not permit this action."}
    files = files if files is not None else MultiValueDict()
    data, uploads = prefixed(name, with_page_defaults(_forms(row)[name], payload), files)
    form = _forms(row, data, uploads, name)[name]
    if not form.is_valid():
        return status.HTTP_400_BAD_REQUEST, {"detail": "Check the fields.", "errors": form.errors.get_json_data()}
    before = row.history.order_by("-pk").values_list("pk", flat=True).first() or 0
    try:
        WORKSPACE_ACTIONS[name](SimpleNamespace(user=user, FILES=uploads), row.pk, row, form.cleaned_data,
                                user.username)
    except (PermissionError, ValueError) as exc:
        code, message = _classify(exc)
        return code, {"detail": message}
    row.refresh_from_db()
    return status.HTTP_200_OK, {"case": row.number, "stage": row.stage, "assessment_status": row.assessment_status,
                                "events": events_json(row.history.filter(pk__gt=before).order_by("pk"))}


def run_action(request, row, name):
    """POST /api/cases/<n>/actions/<name>/: one workspace action."""
    payload = request.data.copy() if hasattr(request.data, "lists") else dict(request.data)
    code, body = perform_action(request.user, row, name, payload, request.FILES)
    return Response(body, status=code)


# --- communications, engagements, remediations ---------------------------------------------------

@api_view(["GET"])
def communication_detail(request, pk):
    row = get_object_or_404(Communication.objects.select_related("case"), pk=pk)
    return Response(communication_json(row, revisions=True))


def _apply_communication(user, row, name, data):
    actor = user.username
    if name == "send":
        communications.send(row.pk, actor=actor, expected_version=int(data.get("expected_version", 0)))
        return None
    if name == "suppress":
        communications.suppress(row.pk, actor=actor, reason=data.get("reason", ""),
                                expected_version=int(data.get("expected_version", 0)))
        return None
    form = RevisionForm(prefixed("draft", data)[0], prefix="draft")
    if not form.is_valid():
        return status.HTTP_400_BAD_REQUEST, {"detail": "Check the draft fields.", "errors": form.errors.get_json_data()}
    fields = dict(form.cleaned_data)
    if "verify" not in data:  # an edit that doesn't mention the request keeps it
        fields.pop("verify")
    communications.edit(row.pk, actor=actor, **fields)
    return None


def perform_communication(user, row, name, data) -> tuple[int, dict]:
    """edit (new revision) / send / suppress a communication, for any caller (API, MCP)."""
    if name not in COMMUNICATION_ACTIONS:
        return status.HTTP_400_BAD_REQUEST, {"detail": "Choose edit, send, or suppress."}
    if not _can_manage_case(user, row.case):
        return status.HTTP_403_FORBIDDEN, {"detail": "Incident tier permissions are required to send, edit, "
                                                     "or suppress this communication."}
    try:
        with transaction.atomic():
            operations.lock_case(row.case_id, user)
            failure = _apply_communication(user, row, name, data)
    except (PermissionError, ValueError) as exc:
        code, message = _classify(exc)
        return code, {"detail": message}
    if failure is not None:
        return failure
    row.refresh_from_db()
    return status.HTTP_200_OK, communication_json(row, revisions=True)


@api_view(["POST"])
def communication_action(request, pk, name):
    """edit (new revision) / send / suppress, each pinned to `expected_version`."""
    row = get_object_or_404(Communication.objects.select_related("case"), pk=pk)
    code, body = perform_communication(request.user, row, name, request.data)
    return Response(body, status=code)


@api_view(["POST"])
def engagement_respond(request, pk):
    """`{"action": "ack" | "complete", "body": "…"}` — as the paged specialist."""
    get_object_or_404(SmeEngagement, pk=pk)

    def act():
        operations.respond_engagement(pk, user=request.user, action=request.data.get("action"),
                                      body=request.data.get("body", ""))
        return Response(engagement_json(SmeEngagement.objects.get(pk=pk)))

    return _guarded(act)


@api_view(["POST"])
def remediation_update(request, pk):
    """`{"state": "open" | "in_progress" | "done", "verification": "…"}`."""
    get_object_or_404(RemediationTask, pk=pk)

    def act():
        operations.update_remediation(pk, user=request.user, state=request.data.get("state"),
                                      verification=request.data.get("verification", ""))
        return Response(remediation_json(RemediationTask.objects.get(pk=pk)))

    return _guarded(act)


# --- reference data and read-only views ----------------------------------------------------------

@api_view(["GET"])
def diagnostic_rules(request):
    return Response([{"id": r.pk, "name": r.name, "provider": r.provider,
                      "comparator": r.comparator, "threshold": r.threshold}
                     for r in DiagnosticRule.objects.order_by("name")])


@api_view(["GET"])
def subject_areas(request):
    return Response([{"id": a.pk, "name": a.name, "description": a.description,
                      "members": [m.username for m in a.members.all()]}
                     for a in SubjectArea.objects.prefetch_related("members").order_by("name")])


@api_view(["GET"])
def outbox(request):
    return Response(outbox_json())


def pending_reviews_json() -> list[dict]:
    """Drafts waiting for a person across open cases, soonest deadline first (flow 4: the clock is Watch's;
    a harness only shows it). The same for every interface (API, MCP list_pending_reviews, wt reviews)."""
    from .models import OPEN_STAGES
    rows = (Communication.objects.filter(state="review", case__stage__in=OPEN_STAGES)
            .select_related("case").prefetch_related("revisions").order_by("review_deadline"))
    return [{**communication_json(c), "drafted_by": c.current.actor,
             "ai_drafted": c.current.actor == communications.ASSISTANT} for c in rows]


@api_view(["GET"])
def pending_reviews(request):
    return Response(pending_reviews_json())


def outbox_json() -> list[dict]:
    """The latest delivery receipts, as every interface returns them (API, MCP, wt outbox)."""
    receipts = OutboxMessage.objects.select_related("revision", "communication__case")
    return [{"id": str(r.id), "communication": str(r.communication_id), "case": r.communication.case.number,
             "subject": r.revision.subject, "recipients": r.revision.recipients,
             "version": r.revision.version, "delivered_at": _iso(r.delivered_at)}
            for r in receipts.order_by("-delivered_at")[:100]]


def report_json(days="30", examples=False, **filters) -> dict:
    """The reporting summary for any interface (API, MCP get_report, wt report). ValueError on bad days."""
    try:
        days = min(365, max(1, int(days)))
    except (TypeError, ValueError) as exc:
        raise ValueError("days must be a number.") from exc
    filters = {key: str(filters.get(key) or "")[:128] for key in ("customer", "service", "supplier", "severity")}
    return reporting.summarize(days=days, include_examples=bool(examples), **filters)


@api_view(["GET"])
def reports(request):
    params = request.query_params
    try:
        return Response(report_json(params.get("days", "30"), params.get("examples") == "1",
                                    **{key: params.get(key, "") for key in ("customer", "service", "supplier", "severity")}))
    except ValueError as exc:
        return _error(str(exc), status.HTTP_400_BAD_REQUEST)


# --- maintenance windows (ADR-064) ----------------------------------------------------------------

def _window_json(w):
    return {"id": w.pk, "supplier": w.supplier, "customer": w.customer, "service": w.service,
            "starts_at": _iso(w.starts_at), "ends_at": _iso(w.ends_at), "reason": w.reason,
            "created_by": w.created_by, "ended_by": w.ended_by}


def _maintenance_step(fn, created=False):
    from . import maintenance
    try:
        window = fn()
    except PermissionError as exc:
        return _error(str(exc), status.HTTP_403_FORBIDDEN)
    except maintenance.PlanError as exc:
        return _error(str(exc), status.HTTP_400_BAD_REQUEST,
                      errors={k: [{"message": v}] for k, v in exc.errors.items()})
    except LookupError as exc:
        return _error(str(exc), status.HTTP_404_NOT_FOUND)
    except ValueError as exc:
        return _error(str(exc), status.HTTP_409_CONFLICT)
    return Response(_window_json(window), status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@api_view(["GET", "POST"])
def maintenance_windows(request):
    """GET: current and upcoming windows. POST: plan one (any responder)."""
    from . import maintenance
    if request.method == "GET":
        return Response([_window_json(w) for w in maintenance.current()])
    return _maintenance_step(lambda: maintenance.plan(request.user, request.data), created=True)


@api_view(["POST"])
def maintenance_end(request, pk):
    """End a window now, or cancel it before it starts (any responder)."""
    from . import maintenance
    return _maintenance_step(lambda: maintenance.end(request.user, pk))


# --- timers (#77) --------------------------------------------------------------------------------

@api_view(["GET"])
def timer_list(request):
    """Every timer with its highway and race value and what fires (`wt timers`)."""
    from . import modes
    return Response({"mode": str(modes.current_mode()), "timers": timers.catalog()})


@api_view(["POST"])
def timer_update(request, key):
    """`{"highway_seconds": 1200, "race_seconds": 600, "reason": "…"}`, admins only, audited."""
    data = request.data
    try:
        return Response(set_timer(request.user, key, data.get("highway_seconds"), data.get("race_seconds"),
                                  str(data.get("reason", ""))))
    except (PermissionError, ValueError) as exc:
        code, message = _classify(exc)
        return _error(message, code)


def set_timer(user, key, highway_seconds, race_seconds, reason) -> dict:
    """Change a timer, for any interface (API, MCP set_timer, wt timer): admins only, audited."""
    timers.update(key, user=user, reason=reason, highway_seconds=highway_seconds, race_seconds=race_seconds)
    return next(t for t in timers.catalog() if t["key"] == key)


# --- operating mode (ADR-053) ----------------------------------------------------------------------

def _mode_step(fn):
    from . import modes
    try:
        fn()
    except (PermissionError, ValueError) as exc:
        code, message = _classify(exc)
        return _error(message, code)
    return Response(modes.status())


@api_view(["GET", "POST"])
def mode(request):
    """GET the mode (race: who, when, why, whether "still racing?" is due; any AI suggestion).
    POST `{"mode": "race" | "highway", "reason": "…"}` to switch (T2 or T3)."""
    from . import modes
    if request.method == "GET":
        return Response(modes.status())
    return _mode_step(lambda: modes.switch(request.user, str(request.data.get("mode", "")),
                                           str(request.data.get("reason", ""))))


@api_view(["POST"])
def mode_still_racing(request):
    from . import modes
    return _mode_step(lambda: modes.still_racing(request.user))


@api_view(["POST"])
def mode_dismiss(request, pk):
    from . import modes
    return _mode_step(lambda: modes.dismiss(request.user, pk, str(request.data.get("reason", ""))))


@api_view(["GET"])
def triage_autonomy(request):
    """ADR-076: each graded matrix entry's record for the triage assistant, widening proposals, and
    active overrides (automatic narrowings, each proposing its matrix PR)."""
    from . import autonomy
    return Response(autonomy.status())


@api_view(["POST"])
def triage_autonomy_clear(request, pk):
    """T3 clears an override with `{"reason": "…"}`: the assistant gets the matrix's action back."""
    from . import autonomy
    try:
        autonomy.clear(request.user, pk, str(request.data.get("reason", "")))
    except (PermissionError, ValueError) as exc:
        code, message = _classify(exc)
        return _error(message, code)
    return Response(autonomy.status())


@api_view(["GET"])
def t2_digest(request):
    """The latest T2 digest (ADR-051 §6): open T2 incidents, what moved and what stalled."""
    from .models import TierDigest
    digest = TierDigest.objects.select_related("recipient").first()
    if digest is None:
        return Response({"digest": None})
    return Response({"digest": {"created_at": digest.created_at.isoformat(), "tier": digest.tier,
                                "recipient": digest.recipient.username if digest.recipient else None,
                                "body": digest.body, "cases": digest.cases, "emailed": bool(digest.transport)}})


# --- hooks (ADR-073) ------------------------------------------------------------------------------

@api_view(["GET", "POST"])
def hook_list(request):
    """GET: active hooks (never their secrets), recent deliveries, and the event catalog.
    POST (admins): `{"url", "secret", "events": [...], "filters": {"source": [...]}, "description"}`."""
    from . import hooks
    from .models import WebhookSubscription
    if request.method == "POST":
        data = request.data
        try:
            hook = hooks.create(request.user, url=str(data.get("url", "")), secret=str(data.get("secret", "")),
                                events=data.get("events") or [], filters=data.get("filters") or {},
                                description=str(data.get("description", "")))
        except (PermissionError, ValueError) as exc:
            code, message = _classify(exc)
            return _error(message, code)
        return Response(hooks.as_dict(hook), status=201)
    return Response({"hooks": [hooks.as_dict(h, deliveries=5) for h in WebhookSubscription.objects.filter(active=True)],
                     "events": hooks.EVENTS, "filter_fields": list(hooks.FILTER_FIELDS)})


@api_view(["DELETE"])
def hook_detail(request, pk):
    from . import hooks
    try:
        removed = hooks.remove(request.user, pk)
    except PermissionError as exc:
        return _error(str(exc), 403)
    return Response(status=204) if removed else _error("No such hook.", 404)
