"""Planned maintenance windows (ADR-064).

A signal during planned work is expected noise, but not ignorable: customers can still be hurt more
than planned. So signals in scope still open or attach to assessments, each annotated with the
window, and automatic promotion is held while it lasts. Degradation inside a window parks the
assessment in monitoring with a recheck just after the window ends, when the normal rules apply.
A person can still promote at any time.

Windows are planned and ended here, the one implementation behind the API, `wt`, MCP and the
mode page. A window is a third party's planned work, a supplier's or a customer's; it names one.
Our own releases and planned work are race mode (ADR-053), so the two can show side by side.
"""
from datetime import datetime, timedelta

from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import assessments
from .models import Case, MaintenanceWindow, ServiceDependency

MAINTENANCE_ACTOR = "system:maintenance"
RECHECK_AFTER = timedelta(minutes=1)
MAX_LENGTH = timedelta(days=7)
SCOPE_FIELDS = ("supplier", "customer", "service")


class PlanError(ValueError):
    """The window can't be planned as given; `errors` maps each field to what's wrong."""

    def __init__(self, errors: dict):
        super().__init__("Check the fields.")
        self.errors = errors


def _require_responder(user):
    from .permissions import user_tier_rank
    if user_tier_rank(user) < 0:
        raise PermissionError("A responder role is required to plan or end maintenance.")


def parse_when(value):
    """A datetime, or an ISO 8601 string; a time without a zone (a browser's datetime-local) is
    read in the server's time zone. None when it can't be read."""
    if isinstance(value, datetime):
        moment = value
    else:
        moment = parse_datetime(str(value or "").strip())
    if moment is not None and timezone.is_naive(moment):
        moment = timezone.make_aware(moment)
    return moment


def current(at=None):
    """Windows in effect now or still to come, soonest first."""
    at = at or timezone.now()
    return MaintenanceWindow.objects.filter(ends_at__gt=at).order_by("starts_at")


def in_effect(at=None):
    """Windows in effect right now: what the maintenance strip shows."""
    at = at or timezone.now()
    return current(at).filter(starts_at__lte=at)


def plan(user, data: dict) -> MaintenanceWindow:
    """Plan a window from `data` (supplier/customer/service, starts_at (default now), ends_at,
    reason). Any responder; at most seven days; it names the supplier or customer doing the work,
    and `service` narrows it."""
    _require_responder(user)
    errors = {}
    starts = parse_when(data.get("starts_at")) if data.get("starts_at") else timezone.now()
    ends = parse_when(data.get("ends_at"))
    scope = {k: str(data.get(k) or "").strip()[:128] for k in SCOPE_FIELDS}
    reason = str(data.get("reason") or "").strip()
    if not (scope["supplier"] or scope["customer"]):
        errors["scope"] = ("Name the supplier or customer whose work it is. Our own planned work is "
                           "race mode, not a maintenance window." if scope["service"] else
                           "Name the supplier or customer whose work it is.")
    if starts is None:
        errors["starts_at"] = "Use an ISO 8601 time, e.g. 2026-11-20T02:00:00Z."
    if ends is None:
        errors["ends_at"] = "Use an ISO 8601 time, e.g. 2026-11-20T04:00:00Z."
    elif starts is not None and not timedelta(0) < ends - starts <= MAX_LENGTH:
        errors["ends_at"] = "End after the start, within 7 days."
    if not reason:
        errors["reason"] = "Say what the planned work is."
    if errors:
        raise PlanError(errors)
    return MaintenanceWindow.objects.create(starts_at=starts, ends_at=ends, reason=reason[:512],
                                            created_by=user.username, **scope)


def end(user, window_id, at=None) -> MaintenanceWindow:
    """End a window now, or cancel it if it hasn't started. Assessments it was holding are
    rechecked right away instead of at the planned end, and each one's history says so."""
    _require_responder(user)
    at = at or timezone.now()
    window = MaintenanceWindow.objects.filter(pk=window_id).first()
    if window is None:
        raise LookupError(f"No maintenance window {window_id}.")
    if window.ends_at <= at:
        raise ValueError("That window has already ended.")
    started = window.starts_at <= at
    window.starts_at = min(window.starts_at, at)
    window.ends_at, window.ended_by = at, user.username
    window.save(update_fields=["starts_at", "ends_at", "ended_by"])
    if started:
        _recheck_held(window, user.username, at)
    return window


def _recheck_held(window, actor, at):
    recheck = at + RECHECK_AFTER
    held = Case.objects.filter(history__kind="maintenance_window",
                               history__data__window_id=window.pk).distinct()
    for row in held:
        assessments.append(row, "maintenance_ended",
                           f"Planned maintenance ({window.reason}) ended early by {actor}. "
                           "Automatic promotion applies again from the next recheck.",
                           actor, {"window_id": window.pk})
        if row.next_recheck_at and row.next_recheck_at > recheck:
            row.next_recheck_at = recheck
            row.save(update_fields=["next_recheck_at"])


def active_for(row, at=None):
    """The maintenance window covering this assessment now, if any."""
    at = at or timezone.now()
    suppliers = {row.supplier} - {""}
    if row.customer and row.service:
        suppliers |= set(ServiceDependency.objects.filter(
            active=True, customer=row.customer, service=row.service).values_list("supplier", flat=True))
    ours = Q(supplier="") & (Q(customer="") | Q(customer=row.customer)) & (Q(service="") | Q(service=row.service))
    covers = Q(supplier__in=suppliers) & (Q(customer="") | Q(customer=row.customer)) & (Q(service="") | Q(service=row.service))
    # A window scoped to nothing at all would silence everything; never match it.
    scoped = ~Q(supplier="", customer="", service="")
    return (MaintenanceWindow.objects.filter(scoped, starts_at__lte=at, ends_at__gt=at)
            .filter(covers | (ours & ~Q(customer="", service=""))).order_by("ends_at").first())


def annotate(row, window):
    """Note on the assessment, once per window, that its signals arrived during planned work."""
    if row.history.filter(kind="maintenance_window", data__window_id=window.pk).exists():
        return
    assessments.append(
        row, "maintenance_window",
        f"Signal during planned maintenance until {window.ends_at.isoformat()}: {window.reason}. "
        "Automatic promotion is held until it ends; a responder can still promote.",
        MAINTENANCE_ACTOR, {"window_id": window.pk, "ends_at": window.ends_at.isoformat()})


def hold_promotion(row, window, reason):
    """Degradation inside a window: monitor, and recheck right after the window ends."""
    assessments.dispose(row.pk, actor=MAINTENANCE_ACTOR, outcome="monitoring",
                        reason=f"Degradation during planned maintenance ({window.reason}); promotion "
                               f"held until {window.ends_at.isoformat()}. {reason}")
    row.next_recheck_at = window.ends_at + RECHECK_AFTER
    row.save(update_fields=["next_recheck_at"])
