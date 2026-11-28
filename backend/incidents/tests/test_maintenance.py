"""Planned maintenance windows (ADR-064, #66)."""
from datetime import timedelta

import pytest
from django.contrib.auth.models import Group, User
from django.utils import timezone
from rest_framework.test import APIClient

from incidents import automation, maintenance
from incidents.models import (
    AssessmentPolicy, DiagnosticRule, MaintenanceWindow, ServiceDependency,
)

pytestmark = pytest.mark.django_db


def window(**scope):
    now = timezone.now()
    return MaintenanceWindow.objects.create(starts_at=now - timedelta(minutes=5),
                                            ends_at=now + timedelta(hours=1), reason="Square upgrade",
                                            created_by="t1a", **scope)


def signal(**scope):
    data = {"title": "checkout errors", "source": "sumo", "signal": "5xx", "customer": "A",
            "service": "checkout", "payload": {"fixture": True}, **scope}
    return [routed[0] for routed in automation.receive_signal(**data)]


@pytest.fixture
def depends():
    ServiceDependency.objects.create(customer="A", service="checkout", supplier="Square", active=True)


def test_supplier_window_covers_our_own_alert_on_a_dependent_service(depends):
    w = window(supplier="Square")
    [row] = signal()
    note = row.history.get(kind="maintenance_window")
    assert "Square upgrade" in note.body
    assert note.data["window_id"] == w.pk
    signal(source_event_id="again", title="more errors")  # attaches; annotated once per window
    assert row.history.filter(kind="maintenance_window").count() == 1
    assert "Square" in str(w)


@pytest.mark.parametrize("scope, covered", [
    ({"customer": "A", "service": "checkout"}, True),
    ({"customer": "A"}, True),
    ({"service": "checkout"}, True),
    ({"customer": "B"}, False),
    ({"supplier": "GitHub"}, False),
    ({}, False),  # a window scoped to nothing never matches
])
def test_scope_matching(scope, covered):
    window(**scope)
    [row] = signal()
    assert (maintenance.active_for(row) is not None) is covered


def test_expired_or_future_windows_dont_apply():
    now = timezone.now()
    MaintenanceWindow.objects.create(customer="A", starts_at=now + timedelta(hours=1),
                                     ends_at=now + timedelta(hours=2), reason="later", created_by="x")
    MaintenanceWindow.objects.create(customer="A", starts_at=now - timedelta(hours=2),
                                     ends_at=now - timedelta(hours=1), reason="done", created_by="x")
    [row] = signal()
    assert maintenance.active_for(row) is None
    assert not row.history.filter(kind="maintenance_window").exists()


def test_degradation_inside_a_window_monitors_and_rechecks_after_it(depends, settings,
                                                                   django_capture_on_commit_callbacks):
    settings.DEBUG = True
    rule = DiagnosticRule.objects.create(name="errors", provider="fixture", query="q", comparator="above",
                                         threshold=2, minimum_samples=100,
                                         fixture_result={"value": 6, "samples": 800})
    policy = AssessmentPolicy.objects.create(name="p", active=True, customer="A", service="checkout",
                                             auto_promote=True)
    policy.rules.add(rule)
    w = window(supplier="Square")
    [row] = signal()
    with django_capture_on_commit_callbacks(execute=True):
        automation.run(row.pk)
    row.refresh_from_db()
    assert (row.assessment_status, row.promoted_at) == ("monitoring", None)
    assert row.next_recheck_at == w.ends_at + maintenance.RECHECK_AFTER
    assert "promotion held" in row.history.get(kind="monitoring_started").body


@pytest.fixture
def responder():
    user = User.objects.create_user("t1a")
    user.groups.add(Group.objects.get_or_create(name="T1")[0])
    client = APIClient()
    client.force_authenticate(user)
    return client


def test_api_plans_and_lists_windows(responder):
    ends = (timezone.now() + timedelta(hours=2)).isoformat()
    made = responder.post("/api/maintenance/", {"supplier": "Square", "ends_at": ends,
                                                "reason": "Square upgrade"}, format="json")
    assert made.status_code == 201
    assert made.json()["created_by"] == "t1a"
    assert [w["supplier"] for w in responder.get("/api/maintenance/").json()] == ["Square"]


def test_api_validates_windows(responder):
    start = timezone.now()
    bad = responder.post("/api/maintenance/", {"starts_at": "soon", "ends_at": "later"}, format="json")
    assert set(bad.json()["errors"]) == {"scope", "starts_at", "ends_at", "reason"}
    too_long = responder.post("/api/maintenance/", {
        "customer": "A", "reason": "r", "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(days=8)).isoformat()}, format="json")
    assert "ends_at" in too_long.json()["errors"]
    nobody = APIClient()
    nobody.force_authenticate(User.objects.create_user("viewer"))
    assert nobody.post("/api/maintenance/", {}, format="json").status_code == 403


# --- ending early, the strip, the mode page, MCP -------------------------------------------------

def test_ending_early_rechecks_what_the_window_held(depends, responder):
    w = window(supplier="Square")
    [row] = signal()
    row.next_recheck_at = w.ends_at + maintenance.RECHECK_AFTER
    row.save(update_fields=["next_recheck_at"])
    ended = responder.post(f"/api/maintenance/{w.pk}/end/", format="json")
    assert ended.status_code == 200
    assert ended.json()["ended_by"] == "t1a"
    w.refresh_from_db()
    row.refresh_from_db()
    assert w.ends_at <= timezone.now()
    assert row.next_recheck_at <= timezone.now() + maintenance.RECHECK_AFTER
    assert "ended early by t1a" in row.history.get(kind="maintenance_ended").body
    assert maintenance.active_for(row) is None
    assert responder.get("/api/maintenance/").json() == []
    again = responder.post(f"/api/maintenance/{w.pk}/end/", format="json")
    assert again.status_code == 409
    assert responder.post("/api/maintenance/999/end/", format="json").status_code == 404


def test_cancelling_an_upcoming_window_leaves_assessments_alone():
    user = User.objects.create_user("t2a")
    user.groups.add(Group.objects.get_or_create(name="T2")[0])
    now = timezone.now()
    w = MaintenanceWindow.objects.create(customer="A", starts_at=now + timedelta(hours=1),
                                         ends_at=now + timedelta(hours=2), reason="later", created_by="x")
    maintenance.end(user, w.pk)
    w.refresh_from_db()
    assert w.starts_at == w.ends_at
    assert w.ended_by == "t2a"
    assert list(maintenance.current()) == []
    viewer = User.objects.create_user("viewer")
    with pytest.raises(PermissionError):
        maintenance.end(viewer, w.pk)


def test_parse_when_reads_naive_times_in_the_server_zone():
    assert maintenance.parse_when("2026-11-20T02:00").tzinfo is not None
    assert maintenance.parse_when(timezone.now()) is not None
    assert maintenance.parse_when("soon") is None


@pytest.fixture
def browser(client):
    user = User.objects.create_user("t1b", password="pw")
    user.groups.add(Group.objects.get_or_create(name="T1")[0])
    client.force_login(user)
    return client


def test_strip_shows_on_every_page_while_a_window_is_in_effect(browser):
    assert b'aria-label="Maintenance"' not in browser.get("/ui/mode/").content
    window(supplier="Square")
    window(customer="A")
    page = browser.get("/ui/assessments/").content.decode()
    assert 'aria-label="Maintenance"' in page
    assert "Square until" in page
    assert "+1 more" in page


def test_mode_page_plans_and_ends_windows(browser):
    ends = (timezone.localtime() + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    made = browser.post("/ui/mode/", {"op": "plan_maintenance", "supplier": "Square",
                                      "ends_at": ends, "reason": "Square upgrade"})
    assert made.status_code == 302
    assert made.url.endswith("#maintenance")
    w = MaintenanceWindow.objects.get()
    page = browser.get("/ui/mode/").content.decode()
    assert "Square upgrade" in page
    assert "End now" in page
    bad = browser.post("/ui/mode/", {"op": "plan_maintenance", "ends_at": ends}, follow=True)
    assert "Name the supplier or customer" in bad.content.decode()
    browser.post("/ui/mode/", {"op": "end_maintenance", "window": w.pk})
    w.refresh_from_db()
    assert w.ended_by == "t1b"
    gone = browser.post("/ui/mode/", {"op": "end_maintenance", "window": w.pk}, follow=True)
    assert "already ended" in gone.content.decode()


def test_mode_page_hides_planning_from_non_responders(client):
    client.force_login(User.objects.create_user("viewer2"))
    assert "needs a responder role" in client.get("/ui/mode/").content.decode()
    assert client.post("/ui/mode/", {"op": "end_maintenance", "window": 1}).status_code == 403


def test_mcp_plans_lists_and_ends_windows():
    from incidents import mcp_server
    user = User.objects.create_user("t3a")
    user.groups.add(Group.objects.get_or_create(name="T3")[0])
    mcp_server._principal.set(user.pk)
    ends = (timezone.now() + timedelta(hours=1)).isoformat()
    made = mcp_server.plan_maintenance(ends, "Square upgrade", supplier="Square")
    assert made["created_by"] == "t3a"
    assert [w["id"] for w in mcp_server.list_maintenance()] == [made["id"]]
    assert mcp_server.plan_maintenance("later", "")["fields"].keys() >= {"ends_at", "reason", "scope"}
    assert mcp_server.end_maintenance(made["id"])["ended_by"] == "t3a"
    assert "error" in mcp_server.end_maintenance(made["id"])


def test_our_own_planned_work_is_race_mode_not_a_window(responder):
    ends = (timezone.now() + timedelta(hours=1)).isoformat()
    ours = responder.post("/api/maintenance/", {"service": "checkout", "ends_at": ends,
                                                "reason": "our release"}, format="json")
    assert ours.status_code == 400
    assert "race mode" in ours.json()["errors"]["scope"][0]["message"]
    theirs = responder.post("/api/maintenance/", {"customer": "A", "service": "checkout",
                                                  "ends_at": ends, "reason": "their upgrade"}, format="json")
    assert theirs.status_code == 201
