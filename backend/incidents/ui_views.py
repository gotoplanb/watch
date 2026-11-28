"""
Server-rendered incident-management UI (ADR-011): Django templates + HTMX + Alpine +
Tailwind. The working surface for investigators. Mutating
actions reuse the same services/permissions as the API; HTMX swaps the incident body
partial so the page updates without a full reload.
"""
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.models import User
from django.db.models import Q
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import apikeys, envview, irm_schedule, maintenance, modes, services, session_index, timers
from . import checks as checks_svc
from .numbering import canonical
from .models import (
    AnnotationTag,
    Case,
    CaseEvent,
    CaseStage,
    CheckSource,
    CheckSubjectKind,
    Digest,
    EnvStatus,
    LinkKind,
    OnCallShift,
    Problem,
    ProblemStatus,
    SessionCheck,
    Status,
    Tier,
    TierDigest,
    WebhookDelivery,
    WebhookSubscription,
)


def _resolve_target(case, target):
    """Map a 'transition:<id>' / 'case_event:<id>' string to the object, scoped to THIS case (so a
    user can only annotate entries on the case they're viewing)."""
    kind, _, sid = (target or "").partition(":")
    if not sid.isdigit():
        return None
    if kind == "case_event":
        return case.history.filter(pk=int(sid)).first()
    if kind == "transition":
        return case.transitions.filter(pk=int(sid)).first()
    return None


@login_required
@require_GET
def incident_list(request):
    """Cases that reached the incident stage (ADR-069), open first by recency."""
    qs = Case.objects.filter(promoted_at__isnull=False).order_by("-created_at")
    status = request.GET.get("status") or ""
    tier = request.GET.get("tier") or ""
    q = (request.GET.get("q") or "").strip()
    if status == Status.OPEN:
        qs = qs.filter(stage=CaseStage.INCIDENT)
    elif status == Status.RESOLVED:
        qs = qs.filter(resolved_at__isnull=False)
    if tier:
        qs = qs.filter(current_tier=tier)
    if q:
        # one box, both human keys: free text matches the title, CASE-… matches the number
        qs = qs.filter(Q(title__icontains=q) | Q(number__icontains=q) | Q(number=canonical(q) or ""))
    ctx = {
        "incidents": list(qs[:200]),
        "status": status,
        "tier": tier,
        "q": q,
        "statuses": Status.choices,
        "tiers": Tier.choices,
        "digest": TierDigest.objects.select_related("recipient").first(),  # ADR-051 §6
    }
    template = "incidents/_results.html" if request.headers.get("HX-Request") else "incidents/list.html"
    return render(request, template, ctx)


@login_required
@require_GET
def incident_detail(request, pk):
    """`/ui/incidents/<id>/`: the case page (#75), the same one every stage and every intake path uses."""
    get_object_or_404(Case, pk=pk, promoted_at__isnull=False)
    from .operations_ui import workspace
    return workspace(request, pk)


@login_required
@require_GET
def case_detail(request, pk):
    """`/ui/cases/<id>/`: the one link to a case at any stage (IRM pages, `wt`, MCP)."""
    case = get_object_or_404(Case, pk=pk)
    return redirect("ui:assessment_detail", pk=case.pk)


@login_required
@require_GET
def case_handoff(request, pk):
    """The handoff-brief card on its own (ADR-042): a pending card polls this every 2s; the card it
    gets back once the brief is written (or failed) has no poller, which is how the polling stops."""
    case = get_object_or_404(Case, pk=pk)
    return render(request, "incidents/_handoff_card.html", {"case": case, "handoff": services.latest_handoff(case)})


@login_required
@require_POST
def annotate(request, pk):
    """Attach an annotation (note/tag) to ANY timeline event on this incident — a Transition or a
    TimelineEvent (ADR-021). Used to mark up the history for RCA ('this shouldn't have happened')."""
    incident = get_object_or_404(Case, pk=pk)
    obj = _resolve_target(incident, request.POST.get("target"))
    body = (request.POST.get("body") or "").strip()
    tag = request.POST.get("tag") or AnnotationTag.NOTE
    if obj is not None and tag in AnnotationTag.values and (body or tag != AnnotationTag.NOTE):
        services.annotate_event(obj, author=request.user, body=body, tag=tag)
    page = reverse("ui:assessment_detail", args=[incident.pk])
    return redirect(f"{page}#event-{obj.pk}" if isinstance(obj, CaseEvent) else page)


@login_required
@require_GET
def rca(request, pk):
    """Download the incident's full annotated timeline assembled as an RCA Markdown document
    (ADR-021) — the clean input to a root-cause writeup. AI-drafted RCA is a flagged follow-up."""
    incident = get_object_or_404(Case, pk=pk)
    md = services.rca_markdown(incident)
    resp = HttpResponse(md, content_type="text/markdown; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="rca-{incident.id}.md"'
    return resp


# --- On-call schedule (ADR-012) ---

def _aware(dt):
    if dt and timezone.is_naive(dt):
        return timezone.make_aware(dt)
    return dt


def _schedule_ctx():
    return {
        "on_call": {tier.value: services.current_on_call(tier.value) for tier in Tier},
        "shifts": OnCallShift.objects.select_related("user")[:50],
        "tiers": Tier.choices,
        "users": User.objects.order_by("username"),
        "now": timezone.now(),
        "irm_managed": irm_schedule.enabled(),  # ADR-066 §7: edit in IRM, not here
    }


@login_required
@require_GET
def schedule(request):
    return render(request, "incidents/schedule.html", _schedule_ctx())


@login_required
@require_POST
def add_shift(request):
    if irm_schedule.enabled():
        return HttpResponseForbidden("On-call shifts are managed in Grafana IRM (ADR-066).")
    tier = request.POST.get("tier")
    user_id = request.POST.get("user") or ""
    starts = _aware(parse_datetime(request.POST.get("starts_at") or ""))
    ends = _aware(parse_datetime(request.POST.get("ends_at") or ""))
    if (tier in Tier.values and user_id.isdigit() and starts and ends and ends > starts
            and User.objects.filter(pk=user_id).exists()):
        OnCallShift.objects.create(tier=tier, user_id=int(user_id), starts_at=starts, ends_at=ends)
    return render(request, "incidents/_schedule_body.html", _schedule_ctx())


# --- Session Checks (ADR-022): error-span lookup for a session/user ---

@login_required
@require_GET
def check_list(request):
    return render(request, "incidents/checks.html", {
        "checks": SessionCheck.objects.all()[:100],
        "kinds": CheckSubjectKind.choices,
    })


@login_required
@require_POST
def run_check(request):
    """Trigger a check from the UI (source=manual). subject = session correlation id or a user id."""
    kind = request.POST.get("subject_kind")
    subject = (request.POST.get("subject") or "").strip()
    if kind in CheckSubjectKind.values and subject:
        checks_svc.create_and_run(subject_kind=kind, subject_raw=subject, source=CheckSource.MANUAL)
    return redirect("ui:checks")


@login_required
@require_GET
def check_detail(request, pk):
    check = get_object_or_404(SessionCheck, pk=pk)
    return render(request, "incidents/check_detail.html",
                  {"check": check, "spans": check.error_spans.all()})


# --- Outbound event webhooks (ADR-023): register receivers + delivery log ---

@login_required
@require_GET
def webhook_list(request):
    """Hooks (ADR-073): signed webhooks that react to case life-cycle events. Everyone can see them
    and their deliveries; only an admin adds or removes one."""
    from . import hooks
    return render(request, "incidents/webhooks.html", {
        "subscriptions": WebhookSubscription.objects.filter(active=True)[:50],
        "deliveries": WebhookDelivery.objects.select_related("subscription")[:50],
        "catalog": hooks.EVENTS, "filter_fields": hooks.FILTER_FIELDS,
        "can_manage_hooks": request.user.is_staff or request.user.is_superuser,
        "sumo_url": request.build_absolute_uri("/api/signals/sumo"),
    })


@login_required
@require_POST
def add_subscription(request):
    from . import hooks
    filters = {field: [v for v in (request.POST.get(f"filter_{field}") or "").split(",") if v.strip()]
               for field in hooks.FILTER_FIELDS}
    try:
        hooks.create(request.user, url=request.POST.get("url", ""), secret=request.POST.get("secret", ""),
                     events=request.POST.getlist("events"), filters=filters,
                     description=request.POST.get("description", ""))
        messages.success(request, "Hook added.")
    except PermissionError as exc:
        return HttpResponseForbidden(str(exc))
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect("ui:webhooks")


@login_required
@require_POST
def remove_subscription(request, pk):
    from . import hooks
    try:
        hooks.remove(request.user, pk)
    except PermissionError as exc:
        return HttpResponseForbidden(str(exc))
    messages.success(request, "Hook removed; its delivery log stays.")
    return redirect("ui:webhooks")


_SETTINGS = "ui:settings"  # redirect target, reused across the settings write views


@login_required
@require_GET
def settings_view(request):
    """Per-user settings — surfaces *this* user's own ntfy paging subscription (ADR-013). The topic
    carries the NTFY_TOPIC_SECRET suffix, so it's not derivable from the source; showing it only to
    the logged-in owner is the whole point. Also lists the tier fallback topic(s) for the user's tier
    group(s), since a rota gap pages the tier, not the person."""
    base = settings.NTFY_BASE_URL.rstrip("/")
    user_topic = services.paging_topic("user", request.user.id, seed=apikeys.seed_for(request.user))
    tiers = request.user.groups.filter(name__in=[t.value for t in Tier]).values_list("name", flat=True)
    tier_topics = [
        {"tier": t, "topic": services.paging_topic("tier", t), "url": f"{base}/{services.paging_topic('tier', t)}"}
        for t in tiers
    ]
    from .models import EscalationGrade
    return render(request, "incidents/settings.html", {
        # ADR-050 §4: you see your own escalations' grades; the team sees per-tier rates only.
        "my_grades": EscalationGrade.objects.filter(subject="escalation", transition__actor=str(request.user.pk))
                     .select_related("case", "transition").order_by("-created_at")[:20],
        "api_key": apikeys.api_key_for(request.user),
        "api_key_set": bool(settings.API_KEY_SECRET),
        "mcp_key": apikeys.mcp_key_for(request.user),
        "mcp_url": f"{settings.MCP_PUBLIC_BASE_URL.rstrip('/')}/mcp",
        "ingest_base": request.build_absolute_uri("/api/environments").rstrip("/"),
        "ntfy_base": base,
        "user_topic": user_topic,
        "user_topic_url": f"{base}/{user_topic}",
        "tier_topics": tier_topics,
        "topic_secret_set": bool(settings.NTFY_TOPIC_SECRET),
    })


@login_required
@require_POST
def rotate_keys(request):
    """Rotate the current user's seed (ADR-030) — rolls their API key + ntfy topic together. Own
    keyring only; back to settings where the new values render."""
    apikeys.rotate(request.user)
    return redirect(_SETTINGS)


@login_required
@require_POST
def sign_out_everywhere(request):
    """Revoke all of the user's OTHER sessions (ADR-008), keeping the current device signed in. Own
    sessions only — the server-side session store makes this an instant kill, unlike a stateless JWT."""
    n = session_index.flush(request.user, keep=request.session.session_key or "")
    messages.success(request, f"Signed out {n} other session{'' if n == 1 else 's'}.")
    return redirect(_SETTINGS)


@login_required
@require_POST
def change_password(request):
    """Self-service password change (ADR-008). Django's PasswordChangeForm enforces the current
    password + AUTH_PASSWORD_VALIDATORS; update_session_auth_hash keeps THIS session signed in
    (the password-hash change would otherwise invalidate the session cookie)."""
    form = PasswordChangeForm(user=request.user, data=request.POST)
    if form.is_valid():
        form.save()
        update_session_auth_hash(request, request.user)  # don't log the user out of their own device
        messages.success(request, "Password changed.")
    else:
        errs = "; ".join(msg for field in form.errors.values() for msg in field)
        messages.error(request, f"Could not change password: {errs}")
    return redirect(_SETTINGS)


def _history_index(request, param, count):
    """Position in a newest-first history: 0 is now, higher is older. Clamped, so a stale bookmark or
    a hand-typed index lands somewhere real instead of 404ing."""
    try:
        i = int(request.GET.get(param, 0))
    except ValueError:
        i = 0
    return max(0, min(i, max(0, count - 1)))


def _pager(request, param, index, count):
    """Older/Newer links for one history, preserving every other query param — so paging the digest
    doesn't yank the status snapshot (or the environment) out from under you."""
    def at(i):
        q = request.GET.copy()
        q[param] = i
        return f"?{q.urlencode()}"

    return {
        "index": index, "count": count,
        "older": at(index + 1) if index + 1 < count else "",
        "newer": at(index - 1) if index > 0 else "",
    }


@login_required
@require_GET
def env_dashboard(request):
    """Per-environment ops status + digests (ADR-028/043) — session-auth, ops-facing.

    The store is schema-less; the *screen* is not. `envview.summarize` turns the posted payload into
    a worst-first list of subsystem rows with a verdict and a staleness read, and both histories
    (snapshots and digests) page independently — the stored history is what "what did it look like an
    hour ago" needs, and it was previously written but never shown."""
    envs = sorted(
        set(EnvStatus.objects.values_list("environment", flat=True))
        | set(Digest.objects.values_list("environment", flat=True))
    )
    if not envs:
        envs = ["prod", "nonprod"]
    env = request.GET.get("env") or envs[0]

    statuses = list(EnvStatus.objects.filter(environment=env)[:100])  # newest first (Meta ordering)
    s_index = _history_index(request, "s", len(statuses))
    status = statuses[s_index] if statuses else None

    special_only = request.GET.get("special") == "1"
    digest_qs = Digest.objects.filter(environment=env)
    if special_only:
        digest_qs = digest_qs.filter(special=True)
    digests = list(digest_qs[:100])
    d_index = _history_index(request, "d", len(digests))
    digest = digests[d_index] if digests else None

    return render(request, "incidents/environments.html", {
        "environments": envs,
        "env": env,
        "status": status,
        "view": envview.summarize(status, historical=s_index > 0),
        "status_pager": _pager(request, "s", s_index, len(statuses)),
        "digest": digest,
        "digest_pager": _pager(request, "d", d_index, len(digests)),
        "special_only": special_only,
    })


# --- Problems (ADR-031): thin ops record, generic timeline, no escalation engine ---
_PROBLEM_DETAIL = "ui:problem_detail"  # redirect target, reused across the write views


@login_required
@require_GET
def problem_list(request):
    return render(request, "incidents/problems.html", {
        "problems": Problem.objects.all()[:200],
        "statuses": ProblemStatus.choices,
    })


@login_required
@require_POST
def problem_create(request):
    title = (request.POST.get("title") or "").strip()
    if not title:
        return redirect("ui:problems")
    p = Problem.objects.create(title=title, description=(request.POST.get("description") or "").strip())
    return redirect(_PROBLEM_DETAIL, pk=p.id)


@login_required
@require_GET
def problem_detail(request, pk):
    problem = get_object_or_404(Problem, pk=pk)
    return render(request, "incidents/problem_detail.html", {
        "problem": problem,
        "timeline": services.timeline(problem),
        "statuses": ProblemStatus.choices,
        "users": User.objects.order_by("username"),
        "links": services.links_for(problem),
        "link_kinds": LinkKind.choices,
        "record_number": problem.number,
    })


@login_required
@require_POST
def problem_add_note(request, pk):
    problem = get_object_or_404(Problem, pk=pk)
    body = (request.POST.get("body") or "").strip()
    if body:
        services.add_note(problem, actor=request.user.username, body=body)
    return redirect(_PROBLEM_DETAIL, pk=pk)


@login_required
@require_POST
def problem_update(request, pk):
    """Status + assignee changes; a status change posts a system event to the shared timeline."""
    problem = get_object_or_404(Problem, pk=pk)
    fields = []
    status = request.POST.get("status")
    if status in ProblemStatus.values and status != problem.status:
        old, problem.status = problem.status, status
        fields.append("status")
        services.post_system_event(problem, f"Status {old} → {status} by {request.user.username}")
    assignee_id = (request.POST.get("assignee") or "").strip()
    if assignee_id.isdigit() and User.objects.filter(pk=assignee_id).exists():
        problem.assignee_id = int(assignee_id)
        fields.append("assignee")
    elif not assignee_id and problem.assignee_id:
        problem.assignee = None
        fields.append("assignee")
    if fields:
        problem.save(update_fields=fields + ["updated_at"])
    return redirect(_PROBLEM_DETAIL, pk=pk)


# --- Generic record links (ADR-031) — shared add/remove across case and problem pages ---

def _record_detail_redirect(record):
    """Redirect back to a record's /ui page after a link add/remove."""
    if isinstance(record, Problem):
        return redirect(_PROBLEM_DETAIL, pk=record.id)
    return redirect("ui:case_detail", pk=record.id)


@login_required
@require_POST
def link_add(request):
    """Link two records by their human numbers (CASE-/PRB-). Redirects back to the source record
    with a success/error message so a bad or missing number isn't a silent no-op."""
    to_number = request.POST.get("to_number", "").strip()
    src = services.record_for_number(request.POST.get("from_number", ""))
    dst = services.record_for_number(to_number)
    if src is None:
        return redirect("ui:incident_list")
    if dst is None:
        messages.error(
            request,
            f"No record found for “{to_number or '—'}”. Enter a record number like CASE-0000-0007 "
            "(shown next to each case and problem).",
        )
        return _record_detail_redirect(src)
    link, created = services.link_records(src, dst, kind=request.POST.get("kind", ""), actor=request.user.username)
    if created:
        messages.success(request, f"Linked {src.number} → {dst.number}.")
    elif link is None:
        messages.error(request, "A record can’t be linked to itself.")
    else:
        messages.info(request, f"{src.number} is already linked to {dst.number}.")
    return _record_detail_redirect(src)


@login_required
@require_POST
def link_remove(request, link_id):
    services.unlink(link_id)
    src = services.record_for_number(request.POST.get("from_number", ""))
    if src is not None:
        return _record_detail_redirect(src)
    return redirect("ui:incident_list")


# --- Timers (#77): every deadline, highway and race values, admin-editable with a reason ---

def _minutes_to_seconds(text: str) -> int:
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter minutes as a number.") from exc
    return round(value * 60)


@login_required
@require_http_methods(["GET", "POST"])
def timers_view(request):
    if request.method == "POST":
        try:
            timers.update(request.POST.get("key", ""), user=request.user, reason=request.POST.get("reason", ""),
                          highway_seconds=_minutes_to_seconds(request.POST.get("highway_minutes")),
                          race_seconds=_minutes_to_seconds(request.POST.get("race_minutes")))
            messages.success(request, "Timer saved. It applies the next time it starts.")
        except PermissionError as exc:
            return HttpResponseForbidden(str(exc))
        except ValueError as exc:
            messages.error(request, str(exc))
        return redirect("ui:timers")
    rows = timers.catalog()
    for row in rows:
        row.update(highway=timers.human(row["highway_seconds"]), race=timers.human(row["race_seconds"]),
                   highway_minutes=f"{row['highway_seconds'] / 60:g}", race_minutes=f"{row['race_seconds'] / 60:g}")
    stages = [(stage, [r for r in rows if r["stage"] == stage]) for stage in ("assessing", "incident", "review", "mode")]
    from .models import TimerChange
    return render(request, "incidents/timers.html", {
        "stages": stages, "mode": modes.current_mode(),
        "can_edit": request.user.is_staff or request.user.is_superuser,
        "changes": TimerChange.objects.select_related("changed_by")[:20],
    })


# --- Operating mode (ADR-053): the switch, the "still racing?" answer, and AI suggestions ---

MODE_PAGE = "ui:mode"
MAINTENANCE_ANCHOR = "#maintenance"


def _end_maintenance(user, post):
    window = maintenance.end(user, post.get("window"))
    return f"Maintenance for {window.scope} ended."


# op → (step, success message or a function of the step's result, anchor on the mode page)
_MODE_STEPS = {
    "switch": (lambda u, p: modes.switch(u, p.get("mode", ""), p.get("reason", "")),
               "Operating mode switched.", ""),
    "still_racing": (lambda u, p: modes.still_racing(u), "Still racing; asked again in a few hours.", ""),
    "dismiss": (lambda u, p: modes.dismiss(u, p.get("suggestion"), p.get("reason", "")),
                "Suggestion dismissed.", ""),
    "plan_maintenance": (lambda u, p: maintenance.plan(u, p), "Maintenance window planned.",
                         MAINTENANCE_ANCHOR),
    "end_maintenance": (_end_maintenance, None, MAINTENANCE_ANCHOR),
}


@login_required
@require_http_methods(["GET", "POST"])
def mode_view(request):
    if request.method == "GET":
        return render(request, "incidents/mode.html",
                      {"windows": list(maintenance.current()), "now_ts": timezone.now()})
    step = _MODE_STEPS.get(request.POST.get("op"))
    if step is None:
        return HttpResponse("Unknown mode step.", status=400)
    run, message, anchor = step
    try:
        result = run(request.user, request.POST)
        messages.success(request, message or result)
    except PermissionError as exc:
        return HttpResponseForbidden(str(exc))
    except maintenance.PlanError as exc:
        for error in exc.errors.values():
            messages.error(request, error)
    except (LookupError, ValueError) as exc:
        messages.error(request, str(exc))
    return redirect(reverse(MODE_PAGE) + anchor)
