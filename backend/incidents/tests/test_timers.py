"""Timers in one catalog with highway and race values (#77): the read path, policy overrides,
audited admin edits, the assessment SLA that pages T2, and the screen, API and MCP read."""
from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth.models import Group, User
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from incidents import assessments, cadence, mcp_server, modes, services, timers
from incidents.models import AssessmentPolicy, OnCallShift, Page, Timer, TimerChange

pytestmark = pytest.mark.django_db


def _admin():
    return User.objects.create_superuser("boss", "boss@example.test", "x")


def _race():
    modes.open_race_window("t3", reason="release")


def test_catalog_is_seeded_with_both_values():
    keys = [t["key"] for t in timers.catalog()]
    assert keys[:2] == ["assessment_sla", "recheck"]
    assert Timer.objects.count() == len(timers.CATALOG)
    assert timers.values("assessment_sla") == (1200, 600)
    assert timers.seconds("assessment_sla") == 1200
    _race()
    assert timers.seconds("assessment_sla") == 600
    Timer.objects.filter(key="assessment_sla").delete()
    assert timers.values("assessment_sla") == (1200, 600)  # falls back to the catalog default


def test_policy_overrides_highway_and_race_never_loosens():
    policy = AssessmentPolicy.objects.create(name="p", review_seconds=60, recheck_minutes=45)
    assert timers.seconds("review_window", policy=policy) == 60
    assert timers.seconds("recheck", policy=policy) == 45 * 60
    assert timers.seconds("communication_sla", policy=policy) == 900  # blank = the catalog
    _race()
    assert timers.seconds("review_window", policy=policy) == 60       # already shorter than race (120)
    assert timers.seconds("recheck", policy=policy) == 15 * 60        # race is shorter


def test_admin_edits_are_audited_and_validated():
    t2 = User.objects.create_user("t2")
    with pytest.raises(PermissionError):
        timers.update("assessment_sla", user=t2, highway_seconds=60, race_seconds=30, reason="x")
    admin = _admin()
    with pytest.raises(ValueError, match="Unknown timer"):
        timers.update("nope", user=admin, highway_seconds=60, race_seconds=30, reason="x")
    with pytest.raises(ValueError, match="why"):
        timers.update("assessment_sla", user=admin, highway_seconds=60, race_seconds=30, reason=" ")
    with pytest.raises(ValueError, match="between"):
        timers.update("assessment_sla", user=admin, highway_seconds=0, race_seconds=30, reason="x")
    timers.update("assessment_sla", user=admin, highway_seconds=1500, race_seconds=300, reason="ops review")
    change = TimerChange.objects.get()
    assert (change.old_highway, change.new_highway, change.reason) == (1200, 1500, "ops review")
    row = next(t for t in timers.catalog() if t["key"] == "assessment_sla")
    assert (row["highway_seconds"], row["updated_by"]) == (1500, "boss")
    assert timers.human(90) == "1m 30s"
    assert timers.human(7200) == "2h"
    assert timers.human(0) == "0s"


def test_assessment_sla_pages_t2_once_when_it_runs_out(settings, django_capture_on_commit_callbacks):
    settings.ESCALATION_LOCAL_MODE = True
    t2 = User.objects.create_user("t2a")
    t2.groups.add(Group.objects.get_or_create(name="T2")[0])
    now = timezone.now()
    OnCallShift.objects.create(tier="T2", user=t2, starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1))
    case, _ = assessments.receive(title="Concern", source="monitor", signal="errors up")
    assert abs((case.assessment_due_at - now).total_seconds() - 1200) < 5
    assert cadence._expire_assessment_sla(case.pk, now) is False  # not yet
    later = case.assessment_due_at + timedelta(seconds=1)
    with django_capture_on_commit_callbacks(execute=True), mock.patch.object(timezone, "now", return_value=later):
        counts = cadence.tick()
    case.refresh_from_db()
    assert counts["assessment_slas"] == 1
    assert case.assignee == t2
    assert case.assessment_escalated_at == later
    assert case.history.filter(kind="assessment_sla_expired", body__contains="paged t2a").exists()
    assert Page.objects.filter(case=case, tier="T2").exists()
    assert cadence._expire_assessment_sla(case.pk, later) is False  # once only


def test_assessment_sla_without_a_t2_on_call_still_records_it():
    case, _ = assessments.receive(title="Quiet rota", source="monitor", signal="errors up")
    assert cadence._expire_assessment_sla(case.pk, case.assessment_due_at + timedelta(seconds=1)) is True
    assert "no T2 on call" in case.history.get(kind="assessment_sla_expired").body


def test_tier_deadlines_and_specialist_windows_come_from_the_catalog(settings):
    settings.ESCALATION_LOCAL_MODE = True
    from incidents.tests.factories import make_incident
    case = make_incident()
    case = services.record_tier_token(case.pk, "T1", "tok")
    assert abs((case.sla_deadline_at - timezone.now()).total_seconds() - 900) < 5
    _race()
    case = services.record_tier_token(case.pk, "T1", "tok2")
    assert abs((case.sla_deadline_at - timezone.now()).total_seconds() - 480) < 5


def test_timers_screen_api_and_mcp_read(settings):
    admin, viewer = _admin(), User.objects.create_user("viewer")
    client = Client()
    client.force_login(viewer)
    page = client.get("/ui/timers/").content.decode()
    assert "Assessment SLA" in page
    assert "Only an admin can change timers." in page
    assert client.post("/ui/timers/", {"key": "assessment_sla", "highway_minutes": "25", "race_minutes": "5",
                                       "reason": "x"}).status_code == 403
    client.force_login(admin)
    assert "Save" in client.get("/ui/timers/").content.decode()
    client.post("/ui/timers/", {"key": "assessment_sla", "highway_minutes": "25", "race_minutes": "5",
                                "reason": "agreed with ops"})
    assert timers.values("assessment_sla") == (1500, 300)
    response = client.post("/ui/timers/", {"key": "assessment_sla", "highway_minutes": "soon",
                                           "race_minutes": "5", "reason": "x"}, follow=True)
    assert "Enter minutes as a number." in response.content.decode()
    assert "agreed with ops" in client.get("/ui/timers/").content.decode()

    api = APIClient()
    api.force_authenticate(viewer)
    listed = api.get("/api/timers/").json()
    assert listed["mode"] == "highway"
    assert listed["timers"][0]["key"] == "assessment_sla"
    assert api.post("/api/timers/recheck/", {"highway_seconds": 600, "race_seconds": 300,
                                             "reason": "x"}, format="json").status_code == 403
    api.force_authenticate(admin)
    changed = api.post("/api/timers/recheck/", {"highway_seconds": 600, "race_seconds": 300, "reason": "x"},
                       format="json").json()
    assert (changed["highway_seconds"], changed["race_seconds"]) == (600, 300)
    assert api.post("/api/timers/recheck/", {"highway_seconds": 600, "race_seconds": 300, "reason": ""},
                    format="json").status_code == 400

    mcp_server._principal.set(viewer.pk)
    read = mcp_server.get_timers()
    assert read["mode"] == "highway"
    assert {t["key"] for t in read["timers"]} >= {"assessment_sla", "tier_sla_t1"}
