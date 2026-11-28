"""
Operating mode service (ADR-035) — highway / race as audited domain state, not a flag.

`current_mode()` is the single read path: the latest open OperatingModeWindow's mode, or
HIGHWAY when none is open (highway is the ambient state and needs no row). Race windows are
declared with an actor + reason and closed with an explicit all-clear, matching the operations
manual's "declared start and all-clear". Decision functions receive mode as a parameter
(never read it themselves) so race-mode behavior later is a code change, not plumbing.
"""
from django.utils import timezone

from . import events
from .models import OperatingMode, OperatingModeWindow, RaceSuggestion


def current_mode() -> str:
    """The active operating mode — the latest open window's mode, defaulting to highway."""
    window = OperatingModeWindow.objects.filter(ended_at__isnull=True).first()
    return window.mode if window else OperatingMode.HIGHWAY


def open_race_window(actor: str, reason: str = "") -> OperatingModeWindow:
    """Declare race mode (idempotent — an already-open race window is returned, not duplicated)."""
    window = OperatingModeWindow.objects.filter(
        mode=OperatingMode.RACE, ended_at__isnull=True
    ).first()
    if window:
        return window
    window = OperatingModeWindow.objects.create(
        mode=OperatingMode.RACE, actor=actor, reason=reason
    )
    events.emit("mode.race.opened", {
        "window_id": str(window.id), "actor": actor, "reason": reason,
        "started_at": window.started_at.isoformat(),
    })
    return window


def close_race_window(actor: str) -> OperatingModeWindow | None:
    """Declare the all-clear: close the open race window (no-op when none is open)."""
    window = OperatingModeWindow.objects.filter(
        mode=OperatingMode.RACE, ended_at__isnull=True
    ).first()
    if window is None:
        return None
    window.ended_at = timezone.now()
    window.save(update_fields=["ended_at"])
    events.emit("mode.race.closed", {
        "window_id": str(window.id), "actor": actor, "ended_at": window.ended_at.isoformat(),
    })
    return window


# --- ADR-053: switching, the "still racing?" prompt, and AI suggestions ---------------------------

def _require_t2(user):
    from . import permissions
    if permissions.user_tier_rank(user) < 1:
        raise PermissionError("Switching the operating mode needs T2 or T3.")


def current_window():
    return OperatingModeWindow.objects.filter(mode=OperatingMode.RACE, ended_at__isnull=True).first()


def switch(user, mode: str, reason: str):
    """T2 or T3 switches the mode, both ways, with a required reason (ADR-053 §1). Opening race mode
    accepts any open AI suggestion. Returns the window opened or closed (None if nothing changed)."""
    _require_t2(user)
    if mode not in (OperatingMode.RACE, OperatingMode.HIGHWAY):
        raise ValueError("Choose race or highway.")
    if not reason.strip():
        raise ValueError("Say why: the reason is shown to everyone." if mode == OperatingMode.RACE
                         else "Give the all-clear reason.")
    if mode == OperatingMode.RACE:
        if current_window():
            return None
        window = open_race_window(user.username, reason=reason.strip())
        RaceSuggestion.objects.filter(state="open").update(
            state="accepted", decided_by=user.username, decided_at=timezone.now(), decision_reason=reason.strip())
        return window
    window = current_window()
    if window is None:
        return None
    window.closed_by, window.close_reason = user.username, reason.strip()
    window.save(update_fields=["closed_by", "close_reason"])
    return close_race_window(user.username)


def still_racing(user):
    """Answer the "still racing?" prompt: keep race mode and reset the interval."""
    _require_t2(user)
    window = current_window()
    if window is None:
        raise ValueError("Not in race mode.")
    window.confirmed_at = timezone.now()
    window.save(update_fields=["confirmed_at"])
    return window


def suggest(reason: str, evidence: dict) -> "RaceSuggestion | None":
    """The AI proposes race mode (never switches it). One open suggestion at a time, highway only."""
    if current_window() or RaceSuggestion.objects.filter(state="open").exists():
        return None
    suggestion = RaceSuggestion.objects.create(reason=reason[:512], evidence=evidence)
    events.emit("mode.race.suggested", {"suggestion_id": str(suggestion.id), "reason": suggestion.reason})
    return suggestion


def dismiss(user, suggestion_id, reason: str):
    _require_t2(user)
    if not reason.strip():
        raise ValueError("Say why you're dismissing it; it grades the suggestion.")
    suggestion = RaceSuggestion.objects.filter(pk=suggestion_id, state="open").first()
    if suggestion is None:
        raise ValueError("No open suggestion with that id.")
    suggestion.state, suggestion.decided_by = "dismissed", user.username
    suggestion.decided_at, suggestion.decision_reason = timezone.now(), reason.strip()
    suggestion.save()
    return suggestion


def status(now=None) -> dict:
    """What every page, `wt mode` and MCP show: the mode, who opened race mode, when and why,
    whether the "still racing?" prompt is due, and any open AI suggestion."""
    from . import timers
    now = now or timezone.now()
    window = current_window()
    suggestion = RaceSuggestion.objects.filter(state="open").first()
    out = {"mode": OperatingMode.RACE if window else OperatingMode.HIGHWAY, "race": None,
           "suggestion": None}
    if window:
        since = window.confirmed_at or window.started_at
        out["race"] = {"opened_by": window.actor, "reason": window.reason,
                       "started_at": window.started_at.isoformat(),
                       "still_racing_due": (now - since).total_seconds() >= timers.seconds("still_racing")}
    elif suggestion:
        out["suggestion"] = {"id": str(suggestion.id), "reason": suggestion.reason,
                             "evidence": suggestion.evidence, "created_at": suggestion.created_at.isoformat()}
    return out
