"""Hooks on case life-cycle events and the Sumo playbook pattern (ADR-073)."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group, User
from django.utils import timezone
from rest_framework.test import APIClient

from incidents import assessments, events, hooks, mcp_server, services
from incidents.models import Case, DeliveryStatus, WebhookDelivery, WebhookSubscription
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db
SECRET = "s" * 16


@pytest.fixture(autouse=True)
def local(settings):
    settings.ESCALATION_LOCAL_MODE = True
    settings.WEBHOOKS_LOCAL_MODE = True
    settings.INTAKE_WEBHOOK_SECRET = "intake-secret"


@pytest.fixture
def post():
    with patch("incidents.events.requests.post") as fake:
        fake.return_value.ok, fake.return_value.status_code = True, 200
        yield fake


@pytest.fixture
def admin():
    return User.objects.create_user("admin", is_staff=True)


def _sent(post):
    return [call.kwargs["headers"]["X-Watch-Event"] for call in post.call_args_list]


def test_creating_hooks_is_admin_only_and_validated(admin):
    t2 = User.objects.create_user("t2")
    with pytest.raises(PermissionError):
        hooks.create(t2, url="https://rx.test/h", secret=SECRET)
    with pytest.raises(ValueError, match="http"):
        hooks.create(admin, url="ftp://rx.test", secret=SECRET)
    with pytest.raises(ValueError, match="16 characters"):
        hooks.create(admin, url="https://rx.test/h", secret="short")
    with pytest.raises(ValueError, match="Unknown event"):
        hooks.create(admin, url="https://rx.test/h", secret=SECRET, events=["case.exploded"])
    with pytest.raises(ValueError, match="Filter on"):
        hooks.create(admin, url="https://rx.test/h", secret=SECRET, filters={"colour": ["red"]})
    with pytest.raises(ValueError, match="map"):
        hooks.create(admin, url="https://rx.test/h", secret=SECRET, filters=["sumo"])
    hook = hooks.create(admin, url="https://rx.test/h", secret=SECRET, events=["case.promoted"],
                        filters={"source": "sumo", "severity": ["P1", " ", "P2"]})
    assert hook.filters == {"source": ["sumo"], "severity": ["P1", "P2"]}
    shown = hooks.as_dict(hook)
    assert "secret" not in shown
    assert shown["events"] == ["case.promoted"]
    assert hooks.remove(admin, hook.pk) is True
    assert hooks.remove(admin, hook.pk) is True  # already off: still "removed"
    t1 = User.objects.create_user("t1")
    with pytest.raises(PermissionError):
        hooks.remove(t1, hook.pk)


def test_filters_pick_the_cases_a_hook_hears_about(admin, post):
    hooks.create(admin, url="https://rx.test/sumo", secret=SECRET, filters={"source": ["sumo"]})
    hooks.create(admin, url="https://rx.test/all", secret=SECRET)
    sumo = make_incident(source="sumo")
    other = make_incident(source="monitor")
    services.acknowledge(sumo.id, actor="t1")
    services.acknowledge(other.id, actor="t1")
    urls = [call.args[0] for call in post.call_args_list]
    assert urls.count("https://rx.test/sumo") == 1
    assert urls.count("https://rx.test/all") == 2
    events.emit("mode.race.opened", {"actor": "t2"})  # no case: only the unfiltered hook hears it
    assert [call.args[0] for call in post.call_args_list][-1] == "https://rx.test/all"
    delivery = WebhookDelivery.objects.filter(event_type="case.acknowledged").first()
    assert delivery.payload["data"]["case"]["source"] in ("sumo", "monitor")


def test_the_life_cycle_events_reach_hooks(admin, post, django_capture_on_commit_callbacks):
    hooks.create(admin, url="https://rx.test/all", secret=SECRET)
    t2 = User.objects.create_user("t2lead")
    t2.groups.add(Group.objects.get_or_create(name="T2")[0])
    case = make_incident()
    services.acknowledge(case.id, actor="t1")
    services.resolve(case.id, actor="t1", reason="fixed")  # not marked for review: closes
    services.set_review(case.id, user=t2, needed=True)     # marked later: moves to review
    assert _sent(post)[-4:] == ["case.acknowledged", "case.resolved", "case.closed", "case.review"]
    assessed, _ = assessments.receive(title="Errors", source="monitor", signal="5xx up")
    assessments.add_evidence(assessed.pk, actor="t1", summary="ok", result="flat")
    assessments.conclude(assessed.pk, actor="t1", verdict="no_issue", confidence="high", reason="flat")
    assessments.dispose(assessed.pk, actor="t1", outcome="no_issue", reason="nothing wrong")
    assert _sent(post)[-2:] == ["case.concluded", "case.closed"]


def test_failed_deliveries_retry_with_backoff_up_to_a_limit(admin, settings):
    hook = hooks.create(admin, url="https://rx.test/down", secret=SECRET)
    with patch("incidents.events.requests.post") as down:
        down.return_value.ok, down.return_value.status_code = False, 503
        events.emit("case.opened", {"case_id": str(make_incident().pk)})
        delivery = WebhookDelivery.objects.get(subscription=hook)
        assert (delivery.status, delivery.attempts) == (DeliveryStatus.FAILED, 1)
        assert hooks.retry_due(timezone.now()) == 0  # backoff: not yet
        assert hooks.retry_due(timezone.now() + timedelta(minutes=2)) == 1
        delivery.refresh_from_db()
        assert delivery.attempts == 2
        WebhookDelivery.objects.filter(pk=delivery.pk).update(attempts=hooks.MAX_ATTEMPTS)
        assert hooks.retry_due(timezone.now() + timedelta(hours=1)) == 0  # gave up
    settings.WEBHOOKS_LOCAL_MODE = False
    assert hooks.retry_due() == 0  # the cloud worker's redrive does this


def _sumo(client, **body):
    return client.post("/api/signals/sumo", body, format="json", HTTP_X_WATCH_WEBHOOK_SECRET="intake-secret")


def test_the_sumo_playbook_call_acks_at_once_with_the_page_group(settings):
    api = APIClient()
    assert api.post("/api/signals/sumo", {}, format="json").status_code == 401
    assert _sumo(api, name="no id").status_code == 400
    first = _sumo(api, alert_id="A-77", name="Checkout error rate", status="Active", description="5xx at 3%",
                  alert_url="https://service.sumologic.com/alert/A-77", service="Checkout", customer="Meridian")
    assert first.status_code == 201
    case = first.json()["cases"][0]
    assert case["page_group"] == "sumo-A-77-T1"
    assert case["url"].endswith(f"/ui/cases/{case['id']}/")
    assert case["stage"] == "assessing"
    retry = _sumo(api, alert_id="A-77", name="Checkout error rate", status="Active")
    assert retry.json()["cases"][0]["id"] == case["id"]  # the playbook retried: same case, no new one
    assert Case.objects.count() == 1
    resolved = _sumo(api, alert_id="A-77", name="Checkout error rate", status="Resolved")
    assert resolved.json()["cases"][0]["id"] == case["id"]  # the recovery found the case (ADR-059)
    row = Case.objects.get(pk=case["id"])
    assert row.correlation_key == "sumo-A-77"
    assert services.page_group(row, "T2") == "sumo-A-77-T2"
    assert services.page_alert(row, "T1")["uid"] == "sumo-A-77-T1"
    other = make_incident()
    assert services.page_group(other, "T1").startswith(f"watch-{settings.PAGING_ENV}-")


def test_hooks_over_the_api_and_mcp(admin):
    api = APIClient()
    viewer = User.objects.create_user("viewer")
    api.force_authenticate(viewer)
    listing = api.get("/api/hooks/").json()
    assert "case.promoted" in listing["events"]
    assert api.post("/api/hooks/", {"url": "https://rx.test/h", "secret": SECRET}, format="json").status_code == 403
    api.force_authenticate(admin)
    assert api.post("/api/hooks/", {"url": "https://rx.test/h", "secret": "x"}, format="json").status_code == 400
    made = api.post("/api/hooks/", {"url": "https://rx.test/h", "secret": SECRET, "events": ["case.closed"],
                                    "filters": {"stage": ["closed"]}}, format="json")
    assert made.status_code == 201
    hook_id = made.json()["id"]
    assert api.get("/api/hooks/").json()["hooks"][0]["filters"] == {"stage": ["closed"]}
    assert api.delete(f"/api/hooks/{hook_id}/").status_code == 204
    assert api.delete("/api/hooks/00000000-0000-0000-0000-000000000000/").status_code == 404
    api.force_authenticate(viewer)
    assert api.delete(f"/api/hooks/{hook_id}/").status_code == 403
    mcp_server._principal.set(viewer.pk)
    assert "error" in mcp_server.add_hook("https://rx.test/m", SECRET)
    assert "error" in mcp_server.remove_hook(hook_id)
    mcp_server._principal.set(admin.pk)
    added = mcp_server.add_hook("https://rx.test/m", SECRET, events=["case.promoted"], filters={"source": ["sumo"]})
    assert added["filters"] == {"source": ["sumo"]}
    assert [h["url"] for h in mcp_server.list_hooks()["hooks"]] == ["https://rx.test/m"]
    assert mcp_server.remove_hook(added["id"]) == {"removed": True}
    assert WebhookSubscription.objects.filter(active=True).count() == 0
