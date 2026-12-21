"""Status feeds (ADR-078): customers follow the updates Watch sends them, over `GET /api/feed/` and
the MCP tool `list_status_updates`, with their own `wf_` principal. Customer names here are invented."""
import inspect
import os
import stat

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from mcp.server.mcpserver.exceptions import ToolError

from incidents import apikeys, authentication, communications, feed, mcp_server
from incidents.models import CaseStage, FeedDelivery, FeedSubscriber
from incidents.operations_forms import PolicyForm
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _secret(settings):
    settings.API_KEY_SECRET = "feed-test-secret"


def _subscriber(slug="acme", customers=("acme-co",), **kw):
    return FeedSubscriber.objects.create(name=slug.title(), slug=slug, customers=list(customers), **kw)


def _case(customer="acme-co", **kw):
    return make_incident(title="checkout errors", customer=customer, service="checkout", **kw)


def _sent(case, recipients, subject="Update: checkout", body="We see a small rise in errors."):
    row = communications.draft(case.pk, actor="t1a", subject=subject, body=body, recipients=recipients)
    return communications.send(row.pk, actor="t1a")


# --- the wf_ key ---

def test_feed_key_is_its_own_principal_and_rotates():
    sub = _subscriber()
    key = apikeys.feed_key_for(sub)
    assert key.startswith(f"wf_{sub.pk}_")
    assert apikeys.subscriber_for_feed_key(key) == sub
    assert authentication.resolve_user_bearer(key) is None  # never a user
    user = User.objects.create_user("t1a")
    assert apikeys.subscriber_for_feed_key(apikeys.mcp_key_for(user)) is None  # a user key never reads a feed
    sub.rotate()
    assert apikeys.subscriber_for_feed_key(key) is None
    assert apikeys.subscriber_for_feed_key(apikeys.feed_key_for(sub)) == sub


@pytest.mark.parametrize("key", ["", "garbage", "wf_x_abc", "wf_999_abc", "wm_1_abc"])
def test_malformed_or_unknown_feed_keys_fail(key):
    _subscriber()
    assert apikeys.subscriber_for_feed_key(key) is None


def test_inactive_subscriber_and_missing_secret(settings):
    sub = _subscriber()
    key = apikeys.feed_key_for(sub)
    FeedSubscriber.objects.filter(pk=sub.pk).update(active=False)
    assert apikeys.subscriber_for_feed_key(key) is None
    settings.API_KEY_SECRET = ""
    assert apikeys.feed_key_for(sub) == ""
    assert apikeys.subscriber_for_feed_key(key) is None


# --- addressing ---

def test_feed_recipients_are_validated_and_normalized():
    _subscriber()
    assert communications.validate_recipients("ops@customer.example, FEED:Acme, feed:acme") == [
        "ops@customer.example", "feed:acme"]
    with pytest.raises(ValueError, match="not an active status feed"):
        communications.validate_recipients(["feed:nobody"])
    with pytest.raises(ValueError, match="not an active status feed"):
        communications.validate_recipients(["feed:Bad Slug!"])


def test_a_feed_that_does_not_cover_the_customer_is_refused_on_draft_and_edit():
    _subscriber()
    other = _case(customer="globex")
    with pytest.raises(ValueError, match="doesn't cover customer globex"):
        communications.draft(other.pk, actor="t1a", subject="s", body="b", recipients=["feed:acme"])
    row = communications.draft(other.pk, actor="t1a", subject="s", body="b", recipients=["ops@customer.example"])
    with pytest.raises(ValueError, match="doesn't cover"):
        communications.edit(row.pk, actor="t1a", expected_version=1, subject="s", body="b",
                            recipients=["feed:acme"], auto_send=False)


def test_policy_feeds_must_cover_the_policys_customer():
    _subscriber()
    base = {"name": "p", "customer": "globex", "service": "", "supplier": "", "active": False, "rules": [],
            "recipients": "feed:acme", "severity": "P3", "impact": "low"}
    form = PolicyForm(data=base)
    assert not form.is_valid()
    assert "cover customer globex" in form.errors["recipients"][0]
    form = PolicyForm(data={**base, "customer": "acme-co"})
    form.is_valid()
    assert "recipients" not in form.errors


# --- delivery ---

def test_sending_records_the_feed_and_emails_only_the_addresses(monkeypatch):
    sent_to = []
    monkeypatch.setattr(communications.notify_email, "send", lambda to, subject, body: sent_to.append(list(to)))
    sub = _subscriber()
    case = _case()
    row = _sent(case, ["ops@customer.example", "feed:acme"])
    assert sent_to == [["ops@customer.example"]]
    delivery = FeedDelivery.objects.get()
    assert (delivery.subscriber, delivery.communication, delivery.kind) == (sub, row, "update")
    event = case.history.filter(kind="communication_sent").get()
    assert "feed:acme" in event.body
    assert event.data["feeds"] == ["acme"]


def test_feed_only_send_and_resolved_kind():
    _subscriber()
    case = _case(stage=CaseStage.CLOSED)
    _sent(case, ["feed:acme"])
    assert FeedDelivery.objects.get().kind == "resolved"
    assert case.history.filter(kind="communication_sent").get().body.startswith("Delivered to feed:acme")


def test_a_feed_that_stopped_covering_the_customer_before_sending_gets_nothing():
    sub = _subscriber()
    case = _case()
    row = communications.draft(case.pk, actor="t1a", subject="s", body="b", recipients=["feed:acme"])
    sub.customers = ["someone-else"]
    sub.save()
    communications.send(row.pk, actor="t1a")
    assert not FeedDelivery.objects.exists()


# --- reading ---

def test_updates_page_by_cursor_and_stay_within_the_subscriber():
    acme, globex = _subscriber(), _subscriber("globex", ["globex"])
    case = _case()
    for n in range(3):
        _sent(case, ["feed:acme"], subject=f"Update {n}")
    _sent(_case(customer="globex"), ["feed:globex"], subject="not yours")
    page = feed.updates_for(acme, 0, 2)
    assert [u["subject"] for u in page["updates"]] == ["Update 0", "Update 1"]
    assert page["has_more"] is True
    assert page["updates"][0] == {**page["updates"][0], "case": case.number, "service": "checkout", "kind": "update"}
    assert set(page["updates"][0]) == {"cursor", "case", "service", "kind", "subject", "body", "sent_at"}
    rest = feed.updates_for(acme, page["next"])
    assert [u["subject"] for u in rest["updates"]] == ["Update 2"]
    assert rest["has_more"] is False
    assert feed.updates_for(acme, rest["next"])["updates"] == []
    assert feed.updates_for(acme, rest["next"])["next"] == rest["next"]
    assert [u["subject"] for u in feed.updates_for(globex)["updates"]] == ["not yours"]


@pytest.mark.parametrize("after,limit", [("x", 5), (-1, 5), (0, 0), (0, 101)])
def test_bad_cursor_or_limit(after, limit):
    sub = _subscriber()
    with pytest.raises(ValueError):
        feed.updates_for(sub, after, limit)


def test_feed_api():
    sub = _subscriber()
    _sent(_case(), ["feed:acme"])
    client = Client()
    assert client.get("/api/feed/").status_code == 401
    user = User.objects.create_user("t1a")
    assert client.get("/api/feed/", HTTP_AUTHORIZATION=f"Bearer {apikeys.mcp_key_for(user)}").status_code == 401
    auth = {"HTTP_AUTHORIZATION": f"Bearer {apikeys.feed_key_for(sub)}"}
    body = client.get("/api/feed/", **auth).json()
    assert body["feed"] == "acme"
    assert len(body["updates"]) == 1
    assert client.get("/api/feed/?limit=0", **auth).status_code == 400
    assert client.post("/api/feed/", **auth).status_code == 405


# --- MCP ---

@pytest.fixture
def as_feed():
    tokens = []

    def _set(sub):  # what the middleware does for a wf_ key: the feed principal and no user
        tokens.append((mcp_server._feed_subscriber, mcp_server._feed_subscriber.set(sub.pk)))
        tokens.append((mcp_server._principal, mcp_server._principal.set(None)))
        return sub

    yield _set
    for var, token in reversed(tokens):
        var.reset(token)


def test_list_status_updates_over_mcp(as_feed):
    sub = _subscriber()
    assert "error" in mcp_server.list_status_updates()  # no feed principal
    as_feed(sub)
    _sent(_case(), ["feed:acme"])
    assert len(mcp_server.list_status_updates()["updates"]) == 1
    assert "error" in mcp_server.list_status_updates(limit=0)


def _dummy(param):
    if param.default is not inspect.Parameter.empty:
        return param.default
    return 1 if param.annotation is int else "CASE-0000-0001"


def test_a_feed_subscriber_can_call_no_case_tool(as_feed):
    as_feed(_subscriber())
    _case()
    names = [t.name for t in mcp_server.mcp._tool_manager.list_tools()]
    assert "list_status_updates" in names
    for name in names:
        if name in mcp_server.FEED_TOOLS:
            continue
        fn = getattr(mcp_server, name)
        args = {p.name: _dummy(p) for p in inspect.signature(fn).parameters.values()}
        try:
            result = fn(**args)
        except ValueError as exc:
            result = {"error": str(exc)}
        assert result == {"error": "not authenticated"}, f"{name} ran for a feed subscriber: {result}"


def test_middleware_routes_a_feed_key_to_the_feed_principal():
    sub = _subscriber()
    seen = []

    async def inner(scope, receive, send):
        seen.append((mcp_server._principal.get(), mcp_server._feed_subscriber.get()))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def send(message):
        pass

    async def receive():  # pragma: no cover - never read
        return {"type": "http.request"}

    from asgiref.sync import async_to_sync
    headers = [(b"authorization", f"Bearer {apikeys.feed_key_for(sub)}".encode())]
    async_to_sync(mcp_server.AuthMiddleware(inner))({"type": "http", "path": "/mcp", "headers": headers}, receive, send)
    assert seen == [(None, sub.pk)]


# --- the key file ---

def test_feed_key_command_writes_a_private_file(tmp_path):
    sub = _subscriber()
    path = tmp_path / "keys" / "acme.key"
    call_command("feed_key", "acme", write=str(path))
    assert path.read_text().strip() == apikeys.feed_key_for(sub)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    old = path.read_text().strip()
    call_command("feed_key", "acme", write=str(path), rotate=True)
    assert path.read_text().strip() != old
    with pytest.raises(CommandError, match="No active feed subscriber"):
        call_command("feed_key", "nobody", write=str(path))


def test_feed_key_command_needs_the_secret(settings, tmp_path):
    _subscriber()
    settings.API_KEY_SECRET = ""
    with pytest.raises(CommandError, match="API_KEY_SECRET"):
        call_command("feed_key", "acme", write=str(tmp_path / "k"))


def test_the_registered_tools_refuse_a_feed_subscriber_before_the_body_runs(as_feed):
    from asgiref.sync import async_to_sync
    as_feed(_subscriber())
    manager = mcp_server.mcp._tool_manager
    list_cases = async_to_sync(manager.get_tool("list_cases").fn)
    with pytest.raises(ToolError, match="not authenticated"):
        list_cases()
    assert "updates" in async_to_sync(manager.get_tool("list_status_updates").fn)()


def _raises(exc):
    def fail(number):
        raise exc
    return fail


def test_expected_failures_reach_the_caller_and_unexpected_ones_stay_hidden(as_feed, monkeypatch):
    from asgiref.sync import async_to_sync
    user = User.objects.create_user("t1a")
    token = mcp_server._principal.set(user.pk)
    try:
        get_case = async_to_sync(mcp_server.mcp._tool_manager.get_tool("get_case").fn)
        monkeypatch.setattr(mcp_server, "_get", _raises(LookupError("no such case")))
        with pytest.raises(ToolError, match="no such case"):
            get_case(number="CASE-0000-0001")
        monkeypatch.setattr(mcp_server, "_get", _raises(RuntimeError("internal detail")))
        with pytest.raises(RuntimeError):  # not a ToolError: the SDK shows only "Error executing tool"
            get_case(number="CASE-0000-0001")
    finally:
        mcp_server._principal.reset(token)


def _listed(principal_var, value):
    """The tool and prompt names a caller sees, through an in-process 2.x client."""
    from mcp import Client
    from asgiref.sync import async_to_sync

    async def go():
        async with Client(mcp_server.mcp) as client:
            return ({t.name for t in (await client.list_tools()).tools},
                    {p.name for p in (await client.list_prompts()).prompts})
    tokens = [(mcp_server._principal, mcp_server._principal.set(None)),
              (mcp_server._feed_subscriber, mcp_server._feed_subscriber.set(None))]
    tokens.append((principal_var, principal_var.set(value)))
    try:
        return async_to_sync(go)()
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def test_each_caller_lists_only_what_it_can_use():
    tools, prompts = _listed(mcp_server._feed_subscriber, _subscriber().pk)
    assert (tools, prompts) == (mcp_server.FEED_TOOLS, set())
    user = User.objects.create_user("t1a")
    tools, prompts = _listed(mcp_server._principal, user.pk)
    assert not tools & mcp_server.FEED_TOOLS
    assert {"list_cases", "get_case", "escalate"} <= tools
    assert "grade_escalations" in prompts


def test_feed_key_command_can_create_the_subscriber(tmp_path):
    path = tmp_path / "demo.key"
    with pytest.raises(CommandError, match="needs at least one --customer"):
        call_command("feed_key", "demo", write=str(path), create="Demo")
    call_command("feed_key", "demo", write=str(path), create="Demo", customer=["demo-co"])
    sub = FeedSubscriber.objects.get(slug="demo")
    assert (sub.name, sub.customers) == ("Demo", ["demo-co"])
    assert path.read_text().strip() == apikeys.feed_key_for(sub)
    call_command("feed_key", "demo", write=str(path), create="Ignored", customer=["other"])  # exists: unchanged
    assert FeedSubscriber.objects.get(slug="demo").customers == ["demo-co"]
