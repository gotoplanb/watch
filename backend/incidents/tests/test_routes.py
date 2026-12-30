"""Route by the answer (ADR-086, F-091): drafts with timers, messages through communications, bugs through
the tracker (here the local Jira stand-in, run in a thread), on-call pages by promotion."""
import importlib.util
import threading
from datetime import timedelta
from pathlib import Path

import pytest
import requests
from django.contrib.auth.models import Group, User
from django.utils import timezone
from rest_framework.test import APIClient

from incidents import answers, cadence, flags, mcp_server, routes, timers, tracker
from incidents.models import Case, Communication, RouteAction, RouteContact
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db

STANDIN = Path(__file__).resolve().parents[3] / "local" / "jira-standin" / "standin.py"


def _load_standin():
    spec = importlib.util.spec_from_file_location("jira_standin", STANDIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


standin = _load_standin()


@pytest.fixture(autouse=True)
def on(settings):
    settings.ESCALATION_LOCAL_MODE = True
    settings.JIRA_URL = ""
    flags.set_provider_for_tests(flags.InMemoryProvider({routes.FLAG: True}))
    yield
    flags.set_provider_for_tests(None)


@pytest.fixture
def jira(settings, tmp_path):
    """The stand-in on a free port; Watch pointed at it."""
    server = standin.serve(0, str(tmp_path / "issues.json"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    settings.JIRA_URL = f"http://127.0.0.1:{server.server_address[1]}"
    yield settings.JIRA_URL
    server.shutdown()
    server.server_close()


def _user(name, tier):
    user = User.objects.create_user(name)
    user.groups.add(Group.objects.get_or_create(name=tier)[0])
    return user


def _assessing(**kw):
    """A case still being assessed (make_incident gives an incident; take it back to assessing)."""
    case = make_incident(title="Checkout errors", **kw)
    Case.objects.filter(pk=case.pk).update(stage="assessing", promoted_at=None, assessment_status="assessing",
                                           current_tier="T1")
    case.refresh_from_db()
    return case


def _answer(case, responsibility, impact, fault_domain="software"):
    return answers.record(case, actor="t1a", reason="r", responsibility=responsibility, impact=impact,
                          fault_domain=fault_domain)


# --- the table ---

@pytest.mark.parametrize("responsibility, impact, want", [
    ("vendor", "low", []),
    ("vendor", "moderate", ["notify_supplier"]),
    ("vendor", "high", ["notify_supplier"]),
    ("internal", "low", ["open_bug"]),
    ("internal", "moderate", ["open_bug", "page_oncall"]),
    ("client", "low", ["notify_client"]),
])
def test_the_answer_decides_the_routes(responsibility, impact, want):
    case = _assessing(supplier="examplepay", customer="acme-co")
    flags.set_provider_for_tests(flags.InMemoryProvider({}))  # plan nothing yet: test the pure table
    _answer(case, responsibility, impact)
    case.refresh_from_db()
    assert routes.wanted(case) == want


def test_no_answer_or_no_impact_routes_nothing():
    case = _assessing()
    assert routes.wanted(case) == []
    answers.record(case, actor="t1a", reason="clean", impact="none")
    case.refresh_from_db()
    assert routes.wanted(case) == []


def test_an_incident_already_paged_isnt_paged_again():
    case = make_incident(title="Checkout errors")
    flags.set_provider_for_tests(flags.InMemoryProvider({}))
    _answer(case, "internal", "high")
    case.refresh_from_db()
    assert routes.wanted(case) == ["open_bug"]


def test_a_contacts_threshold_decides_whether_it_hears():
    RouteContact.objects.create(kind="supplier", name="examplepay", emails=["ops@examplepay.example"], min_impact="high")
    RouteContact.objects.create(kind="client", name="acme-co", emails=["it@acme.example"], min_impact="moderate")
    flags.set_provider_for_tests(flags.InMemoryProvider({}))
    supplier = _assessing(supplier="examplepay")
    _answer(supplier, "vendor", "moderate")
    supplier.refresh_from_db()
    assert routes.wanted(supplier) == []
    client = _assessing(customer="acme-co")
    _answer(client, "client", "low")
    client.refresh_from_db()
    assert routes.wanted(client) == []


# --- drafting ---

def test_the_flag_off_drafts_nothing():
    flags.set_provider_for_tests(flags.InMemoryProvider({}))
    case = _assessing()
    _answer(case, "internal", "low")
    assert not RouteAction.objects.exists()


def test_a_bug_is_drafted_with_its_timer_and_drafted_once():
    case = _assessing()
    _answer(case, "internal", "low")
    [bug] = case.routes.all()
    assert (bug.kind, bug.state) == ("open_bug", "draft")
    assert bug.summary == f"[{case.number}] Checkout errors"
    expected = timers.seconds("route_open_bug")
    assert abs((bug.deadline - bug.created_at).total_seconds() - expected) < 5
    assert case.history.filter(kind="route_drafted").exists()
    _answer(case, "internal", "low")  # the same answer again plans nothing new
    assert case.routes.count() == 1


def test_a_changed_answer_cancels_what_it_no_longer_wants():
    case = _assessing(supplier="examplepay")
    _answer(case, "internal", "high")
    assert set(case.routes.values_list("kind", flat=True)) == {"open_bug", "page_oncall"}
    answers.record(case, actor="t2a", reason="it's the supplier after all", responsibility="vendor")
    states = dict(case.routes.values_list("kind", "state"))
    assert states["open_bug"] == "cancelled"
    assert states["page_oncall"] == "cancelled"
    assert states["notify_supplier"] == "skipped"  # no contact for examplepay


def test_a_message_is_handed_to_communications_with_the_routes_timer():
    RouteContact.objects.create(kind="supplier", name="examplepay", emails=["ops@examplepay.example"])
    case = _assessing(supplier="examplepay")
    _answer(case, "vendor", "high", "environment")
    [route] = case.routes.all()
    assert route.state == "done"
    comm = Communication.objects.get(pk=route.ref)
    assert comm.auto_send
    assert comm.current.recipients == ["ops@examplepay.example"]
    assert "Active incident affecting us" in comm.current.subject
    expected = timers.seconds("route_notify_supplier")
    assert abs((comm.review_deadline - comm.created_at).total_seconds() - expected) < 5


def test_a_message_with_no_contact_is_skipped_with_a_reason():
    case = _assessing(customer="acme-co")
    _answer(case, "client", "low")
    [route] = case.routes.all()
    assert route.state == "skipped"
    assert "no active client contact" in route.error
    assert case.history.filter(kind="route_skipped").exists()


def test_a_message_communications_refuses_fails_visibly(monkeypatch):
    RouteContact.objects.create(kind="client", name="acme-co", emails=["it@acme.example"])
    from incidents import communications

    def refuse(*args, **kwargs):
        raise ValueError("the review window is out of range")
    monkeypatch.setattr(communications, "draft", refuse)
    case = _assessing(customer="acme-co")
    _answer(case, "client", "moderate")
    [route] = case.routes.all()
    assert route.state == "failed"
    assert "out of range" in route.error


# --- doing it ---

def test_a_bug_opens_in_the_tracker(jira):
    case = _assessing()
    _answer(case, "internal", "high")
    bug = case.routes.get(kind="open_bug")
    routes.execute(bug, "t1a")
    bug.refresh_from_db()
    assert (bug.state, bug.ref) == ("done", "WATCH-1")
    issue = requests.get(f"{jira}/rest/api/2/issue/WATCH-1", timeout=5).json()
    assert issue["fields"]["priority"] == {"name": "High"}
    assert issue["fields"]["labels"] == ["watch", case.number]
    assert issue["fields"]["issuetype"] == {"name": "Bug"}
    event = case.history.get(kind="bug_opened")
    assert f"{jira}/browse/WATCH-1" in event.body
    assert answers.acted_at(case) == event.occurred_at  # opening the bug is an act (ADR-085)


def test_no_tracker_fails_visibly():
    case = _assessing()
    _answer(case, "internal", "low")
    bug = case.routes.get()
    routes.execute(bug, "t1a")
    bug.refresh_from_db()
    assert bug.state == "failed"
    assert "No issue tracker" in bug.error


def test_a_tracker_that_refuses_or_cant_be_reached_fails_visibly(settings, tmp_path):
    server = standin.serve(0, None, token="right")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    settings.JIRA_URL, settings.JIRA_USER, settings.JIRA_TOKEN = f"http://127.0.0.1:{server.server_address[1]}", "watch", "wrong"
    try:
        with pytest.raises(tracker.TrackerError, match="HTTP 401"):
            tracker.create_issue("s", "d", impact="low", labels=[])
        settings.JIRA_TOKEN = "right"
        assert tracker.create_issue("s", "d", impact="none", labels=[]) == "WATCH-1"
    finally:
        server.shutdown()
        server.server_close()
    settings.JIRA_URL = "http://127.0.0.1:9"  # nothing listens on the discard port
    with pytest.raises(tracker.TrackerError, match="couldn't be reached"):
        tracker.create_issue("s", "d", impact="low", labels=[])


def test_a_tracker_answer_with_no_key_fails(monkeypatch, settings):
    settings.JIRA_URL = "http://tracker.example"

    class Reply:
        status_code = 201

        def json(self):
            return {}
    monkeypatch.setattr(tracker.requests, "post", lambda *a, **k: Reply())
    with pytest.raises(tracker.TrackerError, match="no issue key"):
        tracker.create_issue("s", "d", impact="low", labels=[])


def test_paging_the_on_call_promotes_the_case():
    case = _assessing()
    _answer(case, "internal", "high")
    page = case.routes.get(kind="page_oncall")
    routes.execute(page, "system:deadline")
    page.refresh_from_db()
    case.refresh_from_db()
    assert page.state == "done"
    assert case.stage == "incident"
    assert case.history.filter(kind="incident_promoted").exists()
    again = RouteAction.objects.create(case=case, kind="page_oncall", summary="s")
    routes.execute(again, "t1a")
    again.refresh_from_db()
    assert "already an incident" in case.history.filter(kind="route_done").latest("pk").body


def test_a_page_that_cant_promote_fails_visibly():
    case = _assessing()
    Case.objects.filter(pk=case.pk).update(stage="closed", assessment_status="no_issue")
    page = RouteAction.objects.create(case=case, kind="page_oncall", summary="s")
    routes.execute(page, "t1a")
    page.refresh_from_db()
    assert page.state == "failed"


# --- a person's say ---

def test_a_person_can_send_cancel_or_edit_a_draft(jira):
    case = _assessing()
    _answer(case, "internal", "low")
    bug = case.routes.get()
    edited = routes.decide(case, route_id=bug.pk, decision="edit", actor="t1a", expected_version=1,
                           summary="Checkout 500s after the 14:00 deploy")
    assert (edited.revision, edited.summary) == (2, "Checkout 500s after the 14:00 deploy")
    with pytest.raises(routes.Stale):
        routes.decide(case, route_id=bug.pk, decision="send", actor="t1a", expected_version=1)
    sent = routes.decide(case, route_id=bug.pk, decision="send", actor="t1a", expected_version=2)
    assert sent.state == "done"
    with pytest.raises(ValueError, match="only a draft"):
        routes.decide(case, route_id=bug.pk, decision="cancel", actor="t1a")
    other = RouteAction.objects.create(case=case, kind="open_bug", summary="s",
                                       deadline=timezone.now() + timedelta(minutes=5))
    assert routes.decide(case, route_id=other.pk, decision="cancel", actor="t1a").state == "cancelled"


@pytest.mark.parametrize("kwargs, message", [
    ({"decision": "maybe"}, "decision is one of"),
    ({"decision": "edit"}, "new summary or body"),
])
def test_bad_decisions_are_refused(kwargs, message):
    case = _assessing()
    action = RouteAction.objects.create(case=case, kind="open_bug", summary="s")
    with pytest.raises(ValueError, match=message):
        routes.decide(case, route_id=action.pk, actor="t1a", **kwargs)


def test_a_route_from_another_case_is_refused():
    action = RouteAction.objects.create(case=_assessing(), kind="open_bug", summary="s")
    other = _assessing()
    with pytest.raises(ValueError, match="No route"):
        routes.decide(other, route_id=action.pk, decision="send", actor="t1a")


# --- the timer ---

def test_the_sweep_does_a_draft_whose_timer_ran_out():
    case = _assessing()
    _answer(case, "internal", "low")
    bug = case.routes.get()
    assert routes.run_due(bug.pk, timezone.now()) is False  # not yet
    RouteAction.objects.filter(pk=bug.pk).update(deadline=timezone.now() - timedelta(seconds=1))
    counts = cadence.tick()
    bug.refresh_from_db()
    assert counts["routes"] == 1
    assert bug.state == "failed"  # no tracker configured in this test; the sweep still did it
    assert bug.decided_by == "system:deadline"


# --- the surfaces ---

def test_routes_on_the_api_mcp_and_case_detail(jira):
    t1 = _user("t1", "T1")
    case = _assessing()
    _answer(case, "internal", "low")
    bug = case.routes.get()
    client = APIClient()
    client.force_authenticate(t1)
    detail = client.get(f"/api/cases/{case.number}/").json()
    assert [r["kind"] for r in detail["routes"]] == ["open_bug"]
    assert client.get("/api/cases/").json()[0]["routes"] is None  # detail only
    reply = client.post(f"/api/cases/{case.number}/actions/route/",
                        {"route": str(bug.pk), "decision": "edit", "body": "more detail", "expected_version": 1},
                        format="json")
    assert reply.status_code == 200, reply.content
    token = mcp_server._principal.set(t1.pk)
    try:
        stale = mcp_server.decide_route(case.number, str(bug.pk), "send", expected_version=1)
        done = mcp_server.decide_route(case.number, str(bug.pk), "send", expected_version=2)
    finally:
        mcp_server._principal.reset(token)
    assert "changed" in stale["error"]
    assert "error" not in done, done
    bug.refresh_from_db()
    assert bug.ref == "WATCH-1"


# --- the stand-in itself ---

def test_the_standin_does_the_simple_crud(jira):
    def call(method, path, **kw):
        return requests.request(method, f"{jira}/rest/api/2{path}", timeout=5, **kw)
    assert call("GET", "/myself").json()["accountId"] == "standin"
    assert call("POST", "/issue", json={"fields": {}}).status_code == 400
    made = call("POST", "/issue", json={"fields": {"project": {"key": "OPS"}, "summary": "Disk full",
                                                    "labels": ["watch"]}}).json()
    assert made["key"] == "OPS-1"
    assert call("PUT", "/issue/OPS-1", json={"fields": {"summary": "Disk full on db-2"}}).status_code == 204
    assert call("POST", "/issue/OPS-1/comment", json={"body": "freed 40 GB"}).status_code == 201
    issue = call("GET", "/issue/OPS-1").json()
    assert issue["fields"]["summary"] == "Disk full on db-2"
    assert issue["fields"]["comment"]["comments"][0]["body"] == "freed 40 GB"
    assert call("GET", "/search", params={"jql": "project = OPS AND labels = watch"}).json()["total"] == 1
    assert call("GET", "/search", params={"jql": "project = NONE"}).json()["total"] == 0
    assert requests.get(f"{jira}/browse/OPS-1", timeout=5).json()["key"] == "OPS-1"
    assert call("DELETE", "/issue/OPS-1").status_code == 204
    for method, path in (("GET", "/issue/OPS-1"), ("PUT", "/issue/OPS-1"), ("DELETE", "/issue/OPS-1"),
                         ("POST", "/issue/OPS-1/comment"), ("GET", "/nothing")):
        assert call(method, path, json={}).status_code == 404, (method, path)
    assert requests.get(f"{jira}/browse/OPS-1", timeout=5).status_code == 404
    assert call("POST", "/issue/OPS-1", json={}).status_code == 405


def test_the_standin_keeps_issues_between_runs_and_checks_tokens(tmp_path):
    data = str(tmp_path / "issues.json")
    first = standin.Store(data)
    first.create({"summary": "one"})
    again = standin.Store(data)
    assert again.get("WATCH-1")["fields"]["summary"] == "one"
    assert again.create({"summary": "two"})["key"] == "WATCH-2"
    server = standin.serve(0, None, token="secret")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}/rest/api/2/myself"
    try:
        assert requests.get(base, timeout=5).status_code == 401
        assert requests.get(base, headers={"Authorization": "Bearer secret"}, timeout=5).status_code == 200
        assert requests.get(base, auth=("me", "secret"), timeout=5).status_code == 200
    finally:
        server.shutdown()
        server.server_close()
