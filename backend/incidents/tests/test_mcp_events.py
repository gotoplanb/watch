"""MCP Events over status feeds (ADR-078 §6, SEP-3415): a feed subscriber polls or streams
`status.update`, reading the same deliveries as GET /api/feed/. Behind the `mcp_events` flag.
Driven through an in-process 2.x client, so the wire shapes are the real ones. Names are invented."""
import pytest
from asgiref.sync import async_to_sync
from mcp import Client
from mcp.client.extension import ClientExtension
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError

from incidents import communications, flags, mcp_events, mcp_server
from incidents.models import FeedSubscriber
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db


class Principal:
    """Stands in for the MCP auth middleware's feed contextvar."""
    subscriber_id = None

    def get(self):
        return self.subscriber_id


@pytest.fixture
def principal():
    return Principal()


@pytest.fixture
def server(principal):
    return MCPServer("watch-test", extensions=[mcp_events.WatchEvents(principal.get)])


@pytest.fixture
def acme(principal):
    sub = FeedSubscriber.objects.create(name="Acme", slug="acme", customers=["acme-co"])
    principal.subscriber_id = sub.pk
    return sub


def _send(service="checkout", subject="Update"):
    case = make_incident(title="errors", customer="acme-co", service=service)
    row = communications.draft(case.pk, actor="t1a", subject=subject, body="Still watching.", recipients=["feed:acme"])
    communications.send(row.pk, actor="t1a")
    return case


def _call(server, method, params, extensions=()):
    async def go():
        async with Client(server, extensions=list(extensions)) as client:
            try:
                return client.protocol_version, client.server_capabilities, await client.request(method, params)
            except MCPError as exc:  # raised outside the client's task group, not wrapped in an ExceptionGroup
                return exc
    result = async_to_sync(go)()
    if isinstance(result, MCPError):
        raise result
    return result


def _refusal(server, method, params) -> int:
    """The error code a request is refused with."""
    with pytest.raises(MCPError) as exc:
        _call(server, method, params)
    return exc.value.code


def _poll(server, **kw):
    return _call(server, mcp_events.POLL, mcp_events.PollParams(name="status.update", **kw))[2]


# --- the flag ---

def test_the_extension_is_offered_only_while_the_flag_is_on():
    try:
        flags.set_provider_for_tests(flags.InMemoryProvider({}))
        assert mcp_events.extensions(lambda: None) == []
        flags.set_provider_for_tests(flags.InMemoryProvider({mcp_events.FLAG: True}))
        [extension] = mcp_events.extensions(lambda: None)
        assert extension.identifier == "io.modelcontextprotocol/events"
    finally:
        flags.set_provider_for_tests(None)
    assert "io.modelcontextprotocol/events" not in mcp_server.mcp.extensions  # off by default


# --- list and poll ---

def test_discovery_advertises_events_and_lists_status_update(server, acme):
    version, capabilities, result = _call(server, mcp_events.LIST, mcp_events.ListParams())
    assert version == "2026-07-28"
    assert "io.modelcontextprotocol/events" in capabilities.extensions
    [descriptor] = result.events
    assert descriptor["name"] == "status.update"
    assert descriptor["delivery"] == ["poll", "push", "webhook"]


def test_poll_starts_from_now_then_returns_new_updates_in_order(server, acme):
    _send(subject="before subscribing")
    first = _poll(server, cursor=None)
    assert first.events == []
    _send(subject="one")
    _send(subject="two")
    batch = _poll(server, cursor=first.cursor)
    assert [e["data"]["subject"] for e in batch.events] == ["one", "two"]
    assert batch.events[0]["eventId"].startswith("feed-delivery-")
    assert set(batch.events[0]) == {"eventId", "name", "timestamp", "data"}
    assert batch.has_more is False
    assert batch.next_poll_ms == mcp_events.POLL_MS
    assert _poll(server, cursor=batch.cursor).events == []


def test_poll_pages_filters_and_honours_max_age(server, acme):
    start = _poll(server, cursor=None).cursor
    _send(service="checkout", subject="a")
    _send(service="search", subject="b")
    _send(service="checkout", subject="c")
    page = _poll(server, cursor=start, max_events=1)
    assert ([e["data"]["subject"] for e in page.events], page.has_more) == (["a"], True)
    checkout = _poll(server, cursor=start, arguments={"service": "checkout"})
    assert [e["data"]["subject"] for e in checkout.events] == ["a", "c"]
    quiet = _poll(server, cursor=checkout.cursor, arguments={"service": "checkout"})
    assert quiet.events == []
    assert int(quiet.cursor) >= int(checkout.cursor)
    assert _poll(server, cursor=start, max_age_ms=1).events == []  # all older than 1 ms by now


@pytest.mark.parametrize("params,code", [
    ({"name": "incident.created"}, mcp_events.NOT_FOUND),
    ({"name": "status.update", "arguments": {"severity": "P1"}}, -32602),
    ({"name": "status.update", "arguments": {"service": 3}}, -32602),
    ({"name": "status.update", "cursor": "not-ours"}, -32602),
])
def test_invalid_subscriptions_are_refused(server, acme, params, code):
    assert _refusal(server, mcp_events.POLL, mcp_events.PollParams(**params)) == code


def test_only_a_feed_subscriber_may_subscribe(server, principal):
    for method, params in ((mcp_events.LIST, mcp_events.ListParams()),
                           (mcp_events.POLL, mcp_events.PollParams(name="status.update"))):
        assert _refusal(server, method, params) == mcp_events.FORBIDDEN


# --- push ---

class Collector(ClientExtension):
    identifier = "io.modelcontextprotocol/events"

    def __init__(self):
        self.seen = []

    def notifications(self):
        async def keep(params):
            self.seen.append(params)
        return [mcp_events.ACTIVE.client_binding(keep), mcp_events.OCCURRED.client_binding(keep),
                mcp_events.HEARTBEAT.client_binding(keep)]


def test_stream_confirms_delivers_heartbeats_and_ends_itself(server, acme, monkeypatch):
    start = _poll(server, cursor=None).cursor
    _send(subject="queued while away")
    monkeypatch.setattr(mcp_events, "STREAM_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(mcp_events, "STREAM_MAX_SECONDS", 0.4)
    monkeypatch.setattr(mcp_events, "HEARTBEAT_MS", (100, 100, 100))
    collector = Collector()
    _call(server, mcp_events.STREAM, mcp_events.StreamParams(name="status.update", cursor=start, heartbeat_ms=1),
          extensions=[collector])
    kinds = [type(p).__name__ for p in collector.seen]
    assert kinds[0] == "ActiveParams"
    assert collector.seen[0].heartbeat_ms == 100
    events = [p for p in collector.seen if isinstance(p, mcp_events.EventParams)]
    assert [e.data["subject"] for e in events] == ["queued while away"]
    assert "HeartbeatParams" in kinds
    subscription = collector.seen[0].meta[mcp_events.SUBSCRIPTION_ID]
    assert all(p.meta[mcp_events.SUBSCRIPTION_ID] == subscription for p in collector.seen)


def test_stream_from_now_and_refusals(server, acme, principal, monkeypatch):
    monkeypatch.setattr(mcp_events, "STREAM_MAX_SECONDS", 0)
    _send(subject="old news")
    collector = Collector()
    _call(server, mcp_events.STREAM, mcp_events.StreamParams(name="status.update"), extensions=[collector])
    assert [type(p).__name__ for p in collector.seen] == ["ActiveParams"]
    assert _refusal(server, mcp_events.STREAM, mcp_events.StreamParams(name="nope")) == mcp_events.NOT_FOUND
    principal.subscriber_id = None
    assert _refusal(server, mcp_events.STREAM, mcp_events.StreamParams(name="status.update")) == mcp_events.FORBIDDEN


def test_a_stopping_server_ends_open_streams(server, acme, monkeypatch):
    """The extension's lifespan sets its event on the way out, which the stream loop watches."""
    async def go():
        extension = mcp_events.WatchEvents(lambda: None)
        async with extension.extension_lifespan() as stopping:
            assert not stopping.is_set()
        return stopping.is_set()
    assert async_to_sync(go)() is True
