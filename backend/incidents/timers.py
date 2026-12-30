"""Every deadline in one catalog, with a highway and a race value (#77, ADR-070).

Watch runs on deadlines at every stage of a case: automation works an assessment, but timers force
what must happen anyway (an email goes out, T2 is paged). The catalog names each timer, what fires
when it runs out, and its value in each operating mode (ADR-035/053). `seconds()` is the one read
path: nothing reads a deadline any other way.

Values live in the database (`Timer`), seeded from `CATALOG` and editable by an admin with an
audited reason (`TimerChange`). A timer's new value applies the next time it starts; running
deadlines are never rewritten (ADR-053 §4).
"""
from dataclasses import dataclass

from django.db import transaction

from .models import Timer, TimerChange

HOUR = 3600


@dataclass(frozen=True)
class Spec:
    key: str
    label: str
    stage: str        # assessing | incident | review
    fires: str        # what happens when it runs out
    highway: int      # seconds
    race: int         # seconds
    policy_field: str = ""  # an AssessmentPolicy field that may override it, if any


CATALOG = [
    Spec("assessment_sla", "Assessment SLA", "assessing",
         "The T2 on call is paged and the case is assigned to them.", 20 * 60, 10 * 60),
    Spec("recheck", "Monitoring recheck", "assessing",
         "The policy's checks run again on a case that's being monitored.", 30 * 60, 15 * 60,
         "recheck_minutes"),
    Spec("communication_sla", "Communication SLA", "assessing",
         "The customer update is due; delivered after it counts as late.", 15 * 60, 10 * 60,
         "communication_sla_seconds"),
    Spec("review_window", "Communication review window", "assessing",
         "An authorized draft is sent automatically if no one intervened.", 5 * 60, 2 * 60,
         "review_seconds"),
    Spec("route_notify_supplier", "Route: tell the supplier", "assessing",
         "The drafted message to the supplier is sent, if no one changed or cancelled it (ADR-086).", 3 * 60, 60),
    Spec("route_notify_client", "Route: tell the client", "assessing",
         "The drafted message to the client is sent, if no one changed or cancelled it (ADR-086).", 5 * 60, 2 * 60),
    Spec("route_open_bug", "Route: open a bug", "assessing",
         "The drafted bug is opened in the tracker, if no one changed or cancelled it (ADR-086).", 5 * 60, 2 * 60),
    Spec("route_page_oncall", "Route: page the on-call engineer", "assessing",
         "The case is promoted and T1 is paged, if no one did it or cancelled it first (ADR-086).", 2 * 60, 60),
    Spec("telemetry_lift_max", "Telemetry quiet mode: longest lift", "assessing",
         "A service's quiet mode, lifted for an open case, is restored even if the case is still open (ADR-088).",
         2 * HOUR, HOUR),
    Spec("tier_sla_t1", "T1 limit", "incident",
         "The incident escalates to T2 (system:auto-escalation).", 15 * 60, 8 * 60),
    Spec("tier_sla_t2", "T2 limit", "incident",
         "The incident escalates to T3.", 30 * 60, 15 * 60),
    Spec("tier_sla_t3", "T3 limit", "incident",
         "No higher tier: the case is flagged for operator action and the alarm fires.", 60 * 60, 30 * 60),
    Spec("t1_nudge", "T1 progress nudge", "incident",
         "The T1 assistant posts what changed and the next step; unanswered nudges escalate (ADR-051).",
         5 * 60, 3 * 60),
    Spec("update_cadence", "Stakeholder update draft", "incident",
         "The assistant drafts the next stakeholder update for review (ADR-051).", 30 * 60, 15 * 60),
    Spec("t2_digest", "T2 digest", "incident",
         "The T2 on call gets a digest of open T2 incidents; none in race mode (ADR-051/053).", HOUR, HOUR),
    Spec("specialist_ack", "Specialist acknowledgement", "incident",
         "An unacknowledged specialist page expires; the incident clock is unaffected.", 5 * 60, 3 * 60),
    Spec("still_racing", "Still racing?", "mode",
         "T2 and T3 are asked whether race mode should continue; it never ends on its own.",
         4 * HOUR, 4 * HOUR),
    Spec("rca_to_t3", "RCA to T3", "review",
         "The RCA is overdue for T3 review (internal SLO).", 24 * HOUR, 24 * HOUR),
    Spec("external_rca", "External RCA SLA", "review",
         "The partner RCA is overdue.", 48 * HOUR, 48 * HOUR),
]
SPECS = {spec.key: spec for spec in CATALOG}
POLICY_UNITS = {"recheck_minutes": 60}  # policy fields not stored in seconds


def seed(timer_model=Timer):
    """Create any catalog timer that has no row yet (migrations and tests call this)."""
    for spec in CATALOG:
        timer_model.objects.get_or_create(key=spec.key, defaults={"highway_seconds": spec.highway,
                                                                  "race_seconds": spec.race})


def values(key) -> tuple[int, int]:
    """(highway, race) for a timer: its stored values, else the catalog default."""
    spec = SPECS[key]
    row = Timer.objects.filter(key=key).first()
    return (row.highway_seconds, row.race_seconds) if row else (spec.highway, spec.race)


def seconds(key, *, mode=None, policy=None) -> int:
    """The timer's length now. A policy may override the highway value for its scope; race mode
    uses the shorter of that and the race value, so racing never loosens a deadline."""
    from . import modes
    mode = mode or modes.current_mode()
    highway, race = values(key)
    field = SPECS[key].policy_field
    override = getattr(policy, field, None) if (policy is not None and field) else None
    if override:
        highway = override * POLICY_UNITS.get(field, 1)
    return min(highway, race) if mode == "race" else highway


@transaction.atomic
def update(key, *, user, highway_seconds, race_seconds, reason):
    """Change a timer (admins only), recording who, old → new, and why."""
    if not (user and (user.is_staff or user.is_superuser)):
        raise PermissionError("Only an admin can change timers.")
    if key not in SPECS:
        raise ValueError(f"Unknown timer {key!r}.")
    if not reason.strip():
        raise ValueError("Say why the timer is changing.")
    for value in (highway_seconds, race_seconds):
        if not isinstance(value, int) or not 1 <= value <= 30 * 24 * HOUR:
            raise ValueError("Timers are between 1 second and 30 days.")
    seed()
    row = Timer.objects.select_for_update().get(key=key)
    TimerChange.objects.create(timer=row, changed_by=user, reason=reason.strip(),
                               old_highway=row.highway_seconds, old_race=row.race_seconds,
                               new_highway=highway_seconds, new_race=race_seconds)
    row.highway_seconds, row.race_seconds, row.updated_by = highway_seconds, race_seconds, user
    row.save()
    return row


def catalog() -> list[dict]:
    """Every timer, grouped in stage order, with both values and what fires."""
    rows = {row.key: row for row in Timer.objects.select_related("updated_by")}
    out = []
    for spec in CATALOG:
        row = rows.get(spec.key)
        out.append({"key": spec.key, "label": spec.label, "stage": spec.stage, "fires": spec.fires,
                    "highway_seconds": row.highway_seconds if row else spec.highway,
                    "race_seconds": row.race_seconds if row else spec.race,
                    "policy_override": spec.policy_field or None,
                    "updated_at": row.updated_at.isoformat() if row and row.updated_by_id else None,
                    "updated_by": row.updated_by.username if row and row.updated_by else None})
    return out


def human(value: int) -> str:
    """90 → '1m 30s', 7200 → '2h'."""
    hours, rest = divmod(value, HOUR)
    minutes, secs = divmod(rest, 60)
    parts = [f"{hours}h" if hours else "", f"{minutes}m" if minutes else "", f"{secs}s" if secs else ""]
    return " ".join(p for p in parts if p) or "0s"
