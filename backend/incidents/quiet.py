"""Telemetry quiet mode, lifted during a case (ADR-088, F-092).

To save cost, services emit little by default: each has a quiet-mode flag holding the lowest log level it
emits. While a case is open Watch lifts that flag (to `debug`, say) for the case's services, so the case
gathers detailed evidence, and puts it back afterwards. This is the observational class of autonomy
(ADR-087): safe, bounded and reversible, so Watch acts at once and records it, with no draft.

- A case's services: its own `service`, its policy's service and any service its history names
  (evidence), plus any a person adds.
- A lift lasts while the case is open (assessing or incident), up to the `telemetry_lift_max` timer.
  The operations sweep restores the earlier value when either ends.
- Several cases may lift the same flag; only the last one to end restores it.
- If the flag no longer reads the lifted value at restore time, someone changed it by hand: Watch leaves
  it as it is and says so on the case.
- At most QUIET_MAX_LIFTS flags are lifted at once, across all cases (a cost guard).
- Watch never touches the master `telemetry-quiet-mode` flag, only per-service ones.

Behind the `telemetry_lifts` flag (default off).
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import flags, timers
from .assessments import append
from .models import OPEN_STAGES, Case, QuietFlag, TelemetryLift
from .quiet_providers import ProviderError, for_flag

FLAG = "telemetry_lifts"
ACTOR = "system:quiet-mode"
LIMIT = "telemetry_lift_max"
DECISIONS = ("lift", "restore")
logger = logging.getLogger(__name__)


class Capped(ValueError):
    pass


def enabled() -> bool:
    return flags.is_enabled(FLAG, default=False)


def services_for(case: Case) -> dict[str, str]:
    """{service: why} for the case: its own service first, then any its policy or evidence names."""
    found = {}
    if case.service:
        found[case.service] = "case"
    named = [case.automation_policy.service] if case.automation_policy_id and case.automation_policy.service else []
    for data in case.history.values_list("data", flat=True):
        if isinstance(data, dict):
            one = data.get("service")
            many = data.get("services")
            named += [one] if isinstance(one, str) else []
            named += [s for s in many if isinstance(s, str)] if isinstance(many, list) else []
    for name in named:
        if name:
            found.setdefault(name, "evidence")
    return found


def _event(lift: TelemetryLift, kind: str, body: str, actor: str) -> None:
    flag = lift.quiet_flag
    append(lift.case, kind, body, actor,
           {"lift_id": str(lift.id), "service": flag.service, "flag": flag.flag_key, "provider": flag.provider,
            "previous": lift.previous_value, "lifted": lift.lifted_value, "state": lift.state, "why": lift.why})


def _quiet_flag(service: str) -> QuietFlag:
    flag = QuietFlag.objects.filter(service=service, active=True).first()
    if flag is None:
        raise ValueError(f"No quiet-mode flag is mapped for {service!r}; add one in admin (Quiet flags).")
    return flag


def lift(case: Case, service: str, *, actor: str, why: str = "person", reason: str = "") -> TelemetryLift:
    """Lift the service's quiet mode for this case, now. Idempotent per case and service."""
    flag = _quiet_flag(service)
    with transaction.atomic():
        QuietFlag.objects.select_for_update().get(pk=flag.pk)  # one lift or restore of a flag at a time
        mine = TelemetryLift.objects.filter(case=case, quiet_flag=flag, state="active").first()
        if mine:
            return mine
        others = TelemetryLift.objects.filter(quiet_flag=flag, state="active").first()
        now = timezone.now()
        row = TelemetryLift(case=case, quiet_flag=flag, why=why, lifted_by=actor[:128], lifted_at=now,
                            lifted_value=flag.lifted_value,
                            hard_limit_at=now + timedelta(seconds=timers.seconds(LIMIT, policy=case.automation_policy)))
        if others:
            row.previous_value = others.previous_value
            row.save()
            _event(row, "telemetry_lifted", f"{service}: quiet mode already lifted for {others.case.number}; "
                                            f"this case shares it until {row.hard_limit_at:%H:%M} UTC.", actor)
            return row
        lifted = TelemetryLift.objects.filter(state="active").values("quiet_flag").distinct().count()
        if lifted >= settings.QUIET_MAX_LIFTS:
            raise Capped(f"{lifted} services already have quiet mode lifted (the limit is "
                         f"{settings.QUIET_MAX_LIFTS}); restore one first.")
        provider = for_flag(flag)
        try:
            row.previous_value = provider.get(flag)
            if row.previous_value != flag.lifted_value:
                provider.set(flag, flag.lifted_value, f"Watch {case.number}: lift telemetry quiet mode. {reason}".strip())
        except ProviderError as exc:
            row.state, row.note, row.ended_at, row.ended_by = "failed", str(exc), now, actor[:128]
            row.save()
            _event(row, "telemetry_lift_failed", f"{service}: couldn't lift quiet mode: {exc}", actor)
            return row
        row.save()
    _event(row, "telemetry_lifted",
           f"{service}: quiet mode lifted ({flag.flag_key} {row.previous_value or '(unset)'} → {flag.lifted_value}) "
           f"while the case is open, until {row.hard_limit_at:%H:%M} UTC at the latest.", actor)
    return row


def end(row: TelemetryLift, *, actor: str, note: str) -> TelemetryLift:
    """End a lift: restore the earlier value unless another case still needs it, or someone changed it."""
    flag = row.quiet_flag
    with transaction.atomic():
        QuietFlag.objects.select_for_update().get(pk=flag.pk)
        row.refresh_from_db()
        if row.state != "active":
            return row
        if TelemetryLift.objects.filter(quiet_flag=flag, state="active").exclude(pk=row.pk).exists():
            return _finish(row, "released", actor, f"{note}; another open case still has it lifted")
        provider = for_flag(flag)
        try:
            current = provider.get(flag)
            if current != row.lifted_value:
                return _finish(row, "left", actor, f"{note}; {flag.flag_key} reads {current!r}, not "
                                                   f"{row.lifted_value!r}, so someone changed it: left as it is")
            provider.set(flag, row.previous_value, f"Watch {row.case.number}: restore telemetry quiet mode")
        except ProviderError as exc:
            if row.note != str(exc):  # one event per new error; the sweep keeps retrying
                row.note = str(exc)
                row.save(update_fields=["note"])
                _event(row, "telemetry_restore_failed", f"{flag.service}: couldn't restore quiet mode yet: {exc}", actor)
            return row
        return _finish(row, "restored", actor, f"{note}; {flag.flag_key} back to {row.previous_value or '(unset)'}")


def _finish(row: TelemetryLift, state: str, actor: str, note: str) -> TelemetryLift:
    row.state, row.ended_by, row.ended_at, row.note = state, actor[:128], timezone.now(), note
    row.save(update_fields=["state", "ended_by", "ended_at", "note"])
    _event(row, "telemetry_restored", f"{row.quiet_flag.service}: quiet mode {row.get_state_display().lower()} — {note}.", actor)
    return row


def decide(case: Case, *, service: str, decision: str, actor: str, reason: str = "") -> TelemetryLift:
    """A person lifts or restores a service's quiet mode for the case."""
    if decision not in DECISIONS:
        raise ValueError(f"decision is one of: {', '.join(DECISIONS)}")
    if decision == "lift":
        if case.stage not in OPEN_STAGES:
            raise ValueError("Quiet mode is lifted only while the case is open.")
        return lift(case, service, actor=actor, why="person", reason=reason)
    row = case.telemetry_lifts.filter(quiet_flag__service=service, state="active").first()
    if row is None:
        raise ValueError(f"Quiet mode isn't lifted for {service!r} on this case.")
    return end(row, actor=actor, note=f"restored by {actor}" + (f": {reason}" if reason else ""))


def _auto_lift(case: Case, mapped: set[str], counts: dict) -> None:
    tried = set(case.telemetry_lifts.values_list("quiet_flag__service", flat=True))
    for service, why in services_for(case).items():
        if service in mapped and service not in tried:
            try:
                lift(case, service, actor=ACTOR, why=why)
                counts["telemetry_lifts"] += 1
            except Capped:
                counts["telemetry_capped"] = counts.get("telemetry_capped", 0) + 1


def run(now, counts: dict) -> None:
    """The operations sweep's step: end lifts whose case closed or whose limit passed, then lift for open
    cases that have mapped services and haven't had them lifted yet. A lift ended by its limit isn't
    lifted again for the same case; a person can lift it again."""
    counts.setdefault("telemetry_lifts", 0)
    counts.setdefault("telemetry_restores", 0)
    for row in TelemetryLift.objects.filter(state="active").select_related("case", "quiet_flag"):
        if row.case.stage not in OPEN_STAGES:
            note = f"the case is {row.case.get_stage_display().lower()}"
        elif row.hard_limit_at <= now:
            note = "its time limit passed"
        else:
            continue
        try:
            if end(row, actor=ACTOR, note=note).state != "active":
                counts["telemetry_restores"] += 1
        except Exception:
            counts["errors"] += 1
            logger.exception("Restoring quiet mode failed")
    if not enabled():
        return
    mapped = set(QuietFlag.objects.filter(active=True).values_list("service", flat=True))
    if not mapped:
        return
    for case in Case.objects.filter(stage__in=OPEN_STAGES).select_related("automation_policy"):
        try:
            _auto_lift(case, mapped, counts)
        except Exception:
            counts["errors"] += 1
            logger.exception("Lifting quiet mode failed")


def as_json(row: TelemetryLift) -> dict:
    flag = row.quiet_flag
    return {"id": str(row.id), "service": flag.service, "flag": flag.flag_key, "provider": flag.provider,
            "why": row.why, "state": row.state, "previous": row.previous_value, "lifted": row.lifted_value,
            "lifted_by": row.lifted_by, "lifted_at": row.lifted_at.isoformat(),
            "hard_limit_at": row.hard_limit_at.isoformat(), "ended_by": row.ended_by,
            "ended_at": row.ended_at.isoformat() if row.ended_at else None, "note": row.note,
            "case": row.case.number}
