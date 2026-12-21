"""Supplier events in (F-085 flow 2, ADR-082): Watch polls a supplier's MCP Events and turns each event
into a supplier signal, fanned out through ServiceDependency. The supplier here is an in-process MCP server
speaking SEP-3415's events/poll. Names are invented."""
from datetime import timedelta

import pytest
from django.utils import timezone
from mcp import Client
from mcp.server.extension import Extension
from mcp.server.mcpserver import MCPServer

from incidents import flags, mcp_events, supplier_events
from incidents.models import Case, CaseStage, ServiceDependency, SupplierFeed

pytestmark = pytest.mark.django_db


def _event(event_id, title="Card authorisations degraded", **data):
    return {"eventId": event_id, "name": "incident.updated", "timestamp": "2026-12-21T16:00:00Z",
            "data": {"title": title, **data}}


class FakeSupplier(Extension):
    """A supplier's MCP server: `pages` maps a cursor to (events, next cursor, has_more, truncated)."""
    identifier = mcp_events.IDENTIFIER

    def __init__(self, pages=None):
        self.pages, self.calls = pages or {}, []

    def methods(self):
        return [mcp_events.POLL.server_binding(self.poll)]

    async def poll(self, ctx, params):
        self.calls.append(params)
        if params.cursor is None:
            return mcp_events.PollResult(events=[], cursor="0")
        events, cursor, more, truncated = self.pages.get(params.cursor, ([], params.cursor, False, False))
        return mcp_events.PollResult(events=events, cursor=cursor, has_more=more, truncated=truncated,
                                     next_poll_ms=30_000)


@pytest.fixture
def supplier(monkeypatch):
    fake = FakeSupplier()
    server = MCPServer("examplepay", extensions=[fake])
    monkeypatch.setattr(supplier_events, "_client", lambda feed: Client(server))
    return fake


@pytest.fixture
def feed():
    ServiceDependency.objects.create(customer="acme-co", service="checkout", supplier="examplepay")
    ServiceDependency.objects.create(customer="globex", service="payments", supplier="examplepay")
    return SupplierFeed.objects.create(name="examplepay", supplier="examplepay", url="https://status.example.test/mcp",
                                       event="incident.updated", correlation_field="incident_id")


def test_the_first_poll_starts_from_now(supplier, feed):
    assert supplier_events.poll_feed(feed.pk) == 0
    feed.refresh_from_db()
    assert (feed.cursor, feed.last_error) == ("0", "")
    assert feed.next_poll_at > timezone.now()
    assert supplier.calls[0].cursor is None
    assert supplier.calls[0].name == "incident.updated"


def test_events_fan_out_to_every_dependent_once(supplier, feed):
    feed.cursor = "0"
    feed.save()
    supplier.pages = {"0": ([_event("evt-1", incident_id="inc-1", url="https://status.example.test/inc-1")],
                            "1", False, False)}
    assert supplier_events.poll_feed(feed.pk) == 1
    cases = Case.objects.order_by("customer")
    assert [(c.customer, c.service, c.stage, c.source) for c in cases] == [
        ("acme-co", "checkout", CaseStage.ASSESSING, "supplier-feed:examplepay"),
        ("globex", "payments", CaseStage.ASSESSING, "supplier-feed:examplepay")]
    assert cases[0].title == "Card authorisations degraded"
    feed.refresh_from_db()
    assert feed.cursor == "1"
    SupplierFeed.objects.filter(pk=feed.pk).update(cursor="0")  # the supplier redelivers the same event
    supplier_events.poll_feed(feed.pk)
    assert Case.objects.count() == 2


def test_a_recovery_attaches_to_its_condition_and_opens_nothing(supplier, feed):
    feed.cursor = "0"
    feed.save()
    supplier.pages = {"0": ([_event("evt-1", incident_id="inc-1")], "1", False, False),
                      "1": ([_event("evt-2", title="Recovered", incident_id="inc-1", state="resolved")], "2",
                            False, False)}
    supplier_events.poll_feed(feed.pk)
    supplier_events.poll_feed(feed.pk)
    assert Case.objects.count() == 2
    assert all(c.stage == CaseStage.ASSESSING for c in Case.objects.all())  # a recovery never resolves


def test_has_more_pages_drain_in_one_sweep_and_a_gap_is_noted(supplier, feed):
    feed.cursor = "0"
    feed.save()
    supplier.pages = {"0": ([_event("evt-1")], "1", True, False), "1": ([_event("evt-2", title="More")], "2", False, True)}
    assert supplier_events.poll_feed(feed.pk) == 2
    feed.refresh_from_db()
    assert feed.cursor == "2"
    assert "missed" in feed.last_error


def test_a_failing_supplier_is_recorded_and_backed_off(monkeypatch, feed):
    def broken(feed):
        raise ConnectionError("supplier unreachable")
    monkeypatch.setattr(supplier_events, "_client", broken)
    now = timezone.now()
    assert supplier_events.poll_feed(feed.pk, now) is None
    feed.refresh_from_db()
    assert "unreachable" in feed.last_error
    assert feed.next_poll_at == now + supplier_events.BACKOFF


def test_the_sweep_polls_due_feeds_only_while_the_flag_is_on(supplier, feed):
    later = SupplierFeed.objects.create(name="later", supplier="examplepay", url="https://x.example.test/mcp",
                                        event="incident.updated", next_poll_at=timezone.now() + timedelta(hours=1))
    counts = {"errors": 0}
    try:
        flags.set_provider_for_tests(flags.InMemoryProvider({}))
        supplier_events.run(timezone.now(), counts)
        assert supplier.calls == []
        flags.set_provider_for_tests(flags.InMemoryProvider({supplier_events.FLAG: True}))
        supplier_events.run(timezone.now(), counts)
    finally:
        flags.set_provider_for_tests(None)
    assert len(supplier.calls) == 1  # `later` isn't due
    assert counts == {"errors": 0, "supplier_signals": 0}
    later.refresh_from_db()
    assert later.last_polled_at is None


def test_errors_are_counted_and_the_sweep_moves_on(monkeypatch, feed):
    monkeypatch.setattr(supplier_events, "poll_feed", lambda pk, now: (_ for _ in ()).throw(RuntimeError("bad event")))
    counts = {"errors": 0}
    try:
        flags.set_provider_for_tests(flags.InMemoryProvider({supplier_events.FLAG: True}))
        supplier_events.run(timezone.now(), counts)
    finally:
        flags.set_provider_for_tests(None)
    assert counts["errors"] == 1


@pytest.mark.parametrize("url,debug,ok", [
    ("https://status.example.test/mcp", False, True),
    ("http://status.example.test/mcp", False, False),
    ("http://localhost:9000/mcp", True, True),
    ("http://localhost:9000/mcp", False, False),
])
def test_only_https_or_local_development(settings, url, debug, ok):
    settings.DEBUG = debug
    if ok:
        assert supplier_events._check_url(url) == url
    else:
        with pytest.raises(ValueError, match="https"):
            supplier_events._check_url(url)


def test_the_token_comes_from_the_environment(monkeypatch, feed):
    feed.token_env = "EXAMPLEPAY_TOKEN"
    monkeypatch.delenv("EXAMPLEPAY_TOKEN", raising=False)
    with pytest.raises(ValueError, match="EXAMPLEPAY_TOKEN isn't set"):
        supplier_events._client(feed)
    monkeypatch.setenv("EXAMPLEPAY_TOKEN", "t0ken")
    assert supplier_events._client(feed) is not None
    feed.token_env = ""
    assert supplier_events._client(feed) is not None


def test_signal_fields(feed):
    signal = supplier_events.signal_for(feed, _event("evt-9", title="", incident_id="inc-9", state="Recovered",
                                                     url="http://not-https.example.test"))
    assert signal["title"] == "examplepay: incident.updated"
    assert signal["source_event_id"] == "examplepay:evt-9"
    assert (signal["correlation_key"], signal["state"], signal["evidence_url"]) == ("inc-9", "resolved", "")
