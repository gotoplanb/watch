"""Race mode made visible and consequential (ADR-053, #78): T2+ switches with a reason, the band on
every page, the "still racing?" prompt, and AI suggestions that never flip the mode."""
from datetime import timedelta

import pytest
from django.contrib.auth.models import Group, User
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from incidents import mcp_server, modes, timers, triage
from incidents.models import OperatingModeWindow, RaceSuggestion, TriageDecision
from incidents.tests.factories import make_incident
from incidents.triage_ai import TriageResult

pytestmark = pytest.mark.django_db


def _user(name, tier=None):
    user = User.objects.create_user(name)
    if tier:
        user.groups.add(Group.objects.get_or_create(name=tier)[0])
    return user


def test_switching_rules():
    t1, t2 = _user("t1", "T1"), _user("t2", "T2")
    with pytest.raises(PermissionError):
        modes.switch(t1, "race", "release")
    with pytest.raises(ValueError, match="Say why"):
        modes.switch(t2, "race", "")
    assert modes.switch(t2, "highway", "nothing to close") is None
    window = modes.switch(t2, "race", "release 2026.48")
    assert modes.switch(t2, "race", "again") is None  # already racing
    assert modes.current_mode() == "race"
    assert window.reason == "release 2026.48"
    assert timers.seconds("assessment_sla") == 600  # race values apply
    modes.switch(t2, "highway", "rolled back")
    assert modes.current_mode() == "highway"


def test_still_racing_prompt_is_due_after_the_interval_and_never_closes_itself():
    t3 = _user("t3", "T3")
    modes.switch(t3, "race", "release")
    later = timezone.now() + timedelta(hours=4, minutes=1)
    assert modes.status()["race"]["still_racing_due"] is False
    assert modes.status(now=later)["race"]["still_racing_due"] is True
    assert modes.current_mode() == "race"  # due, not closed
    OperatingModeWindow.objects.update(started_at=timezone.now() - timedelta(hours=5))
    modes.still_racing(t3)
    assert modes.status()["race"]["still_racing_due"] is False


def _real_internal(case):
    return TriageDecision.objects.create(case=case, actor="system:t1-assistant", responsibility="internal",
                                         fault_domain="software", verdict="real", confidence=0.9)


def test_ai_suggests_race_mode_after_repeated_internal_faults_and_never_switches(settings):
    settings.RACE_SUGGEST_AFTER = 3
    result = TriageResult(responsibility="internal", fault_domain="software", verdict="real", confidence=0.9,
                          rationale="r", provider="stub", model="m")
    for _ in range(2):
        _real_internal(make_incident())
    assert triage._maybe_suggest_race(result) is None  # 2 < 3
    _real_internal(make_incident())
    suggestion = triage._maybe_suggest_race(result)
    assert suggestion
    assert "3 real internal faults" in suggestion.reason
    assert modes.current_mode() == "highway"  # a suggestion never switches
    assert triage._maybe_suggest_race(result) is None  # one open suggestion at a time
    benign = TriageResult(responsibility="vendor", fault_domain="environment", verdict="real", confidence=0.9,
                          rationale="r", provider="stub", model="m")
    assert triage._maybe_suggest_race(benign) is None
    t2 = _user("t2", "T2")
    with pytest.raises(ValueError, match="Say why"):
        modes.dismiss(t2, suggestion.pk, "")
    modes.dismiss(t2, suggestion.pk, "known flaky deploy check")
    suggestion.refresh_from_db()
    assert (suggestion.state, suggestion.decided_by) == ("dismissed", "t2")
    with pytest.raises(ValueError, match="No open suggestion"):
        modes.dismiss(t2, suggestion.pk, "again")


def test_starting_race_mode_accepts_the_open_suggestion():
    suggestion = modes.suggest("3 faults", {"cases": ["CASE-0000-0001"]})
    assert modes.status()["suggestion"]["id"] == str(suggestion.id)
    modes.switch(_user("t2", "T2"), "race", "acting on the suggestion")
    suggestion.refresh_from_db()
    assert suggestion.state == "accepted"
    assert modes.suggest("more", {}) is None  # none while racing


def test_band_on_every_page_and_the_mode_page():
    t1, t2 = _user("t1", "T1"), _user("t2", "T2")
    page = Client()
    page.force_login(t1)
    assert "Race mode" not in page.get("/ui/incidents/").content.decode().split("<main")[1][:800]
    modes.switch(t2, "race", "release 2026.48")
    for path in ("/ui/incidents/", "/ui/assessments/", "/ui/timers/"):
        html = page.get(path).content.decode()
        assert 'aria-label="Operating mode"' in html
        assert "release 2026.48" in html
    assert "Switching needs T2 or T3" in page.get("/ui/mode/").content.decode()
    assert page.post("/ui/mode/", {"op": "switch", "mode": "highway", "reason": "x"}).status_code == 403
    page.force_login(t2)
    OperatingModeWindow.objects.update(started_at=timezone.now() - timedelta(hours=5))
    assert "Still racing?" in page.get("/ui/incidents/").content.decode()
    assert page.post("/ui/mode/", {"op": "still_racing"}).status_code == 302
    assert "Still racing?" not in page.get("/ui/incidents/").content.decode()
    assert page.post("/ui/mode/", {"op": "bogus"}).status_code == 400
    page.post("/ui/mode/", {"op": "switch", "mode": "highway", "reason": ""})  # refused, flashed
    assert modes.current_mode() == "race"
    page.post("/ui/mode/", {"op": "switch", "mode": "highway", "reason": "rolled back"})
    assert modes.current_mode() == "highway"
    suggestion = modes.suggest("3 faults", {})
    assert "Suggestion, not a mode change" in page.get("/ui/incidents/").content.decode()
    page.post("/ui/mode/", {"op": "dismiss", "suggestion": str(suggestion.id), "reason": "flaky"})
    assert RaceSuggestion.objects.get().state == "dismissed"


def test_mode_api_and_mcp():
    t2 = _user("t2", "T2")
    api = APIClient()
    api.force_authenticate(t2)
    assert api.get("/api/mode/").json()["mode"] == "highway"
    assert api.post("/api/mode/", {"mode": "race", "reason": ""}, format="json").status_code == 400
    assert api.post("/api/mode/", {"mode": "race", "reason": "release"}, format="json").json()["mode"] == "race"
    assert api.post("/api/mode/still-racing/", format="json").status_code == 200
    api.post("/api/mode/", {"mode": "highway", "reason": "done"}, format="json")
    suggestion = modes.suggest("faults", {})
    reply = api.post(f"/api/mode/suggestions/{suggestion.id}/dismiss/", {"reason": "flaky"}, format="json")
    assert reply.json()["suggestion"] is None
    api.force_authenticate(_user("t1", "T1"))
    assert api.post("/api/mode/", {"mode": "race", "reason": "x"}, format="json").status_code == 403
    mcp_server._principal.set(t2.pk)
    other = modes.suggest("faults again", {})
    assert mcp_server.dismiss_race_suggestion(str(other.id), "flaky")["suggestion"] is None
