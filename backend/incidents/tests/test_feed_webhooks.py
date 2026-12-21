"""Webhook delivery for status feeds (SEP-3415 webhook mode, ADR-083). The receiver is faked at
`feed_webhooks.post`; the hardened transport itself is tested against a fake urllib3 pool. Names are invented."""
import base64
import hashlib
import hmac
import json
import socket
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from incidents import communications, feed_webhooks as hooks, flags
from incidents.models import FeedSubscriber, FeedWebhook, FeedWebhookDelivery, FeedWebhookVerification
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db
SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
OTHER = "whsec_" + base64.b64encode(b"o" * 32).decode()
URL = "https://hooks.customer.example/watch"


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()


@pytest.fixture
def acme():
    return FeedSubscriber.objects.create(name="Acme", slug="acme", customers=["acme-co"])


class Receiver:
    """A webhook endpoint: echoes verification challenges, answers deliveries with `status`."""

    def __init__(self, status=200, echo=True):
        self.status, self.echo, self.calls = status, echo, []

    def __call__(self, url, body, headers):
        self.calls.append((url, json.loads(body), headers, body))
        message = json.loads(body)
        if message.get("type") == "verification":
            return 200, json.dumps({"challenge": message["challenge"] if self.echo else "nope"}).encode()
        if isinstance(self.status, Exception):
            raise self.status
        return self.status, b"ok"


@pytest.fixture
def receiver(monkeypatch):
    r = Receiver()
    monkeypatch.setattr(hooks, "post", r)
    return r


def _send(service="checkout", subject="Update"):
    case = make_incident(title="t", customer="acme-co", service=service)
    row = communications.draft(case.pk, actor="t1a", subject=subject, body="b", recipients=["feed:acme"])
    communications.send(row.pk, actor="t1a")
    return row


def _subscribe(acme, **kw):
    return hooks.subscribe(acme, name="status.update", arguments=kw.pop("arguments", None), url=kw.pop("url", URL),
                           secret=kw.pop("secret", SECRET), **kw)


# --- checks ---

@pytest.mark.parametrize("secret,ok", [
    (SECRET, True),
    ("whsec_" + base64.b64encode(b"x" * 23).decode(), False),  # too short
    ("whsec_" + base64.b64encode(b"x" * 65).decode(), False),  # too long
    ("secret_" + base64.b64encode(b"x" * 32).decode(), False),
    ("whsec_not*base64", False),
    ("", False),
])
def test_secrets_must_be_standard_webhooks_secrets(secret, ok):
    if ok:
        assert hooks.check_secret(secret) == secret
    else:
        with pytest.raises(hooks.WebhookError, match="whsec_"):
            hooks.check_secret(secret)


@pytest.mark.parametrize("url,allow,ok", [
    (URL, False, True),
    ("http://hooks.customer.example/w", False, False),
    ("https://user:pw@hooks.customer.example/w", False, False),
    ("ftp://hooks.customer.example/w", False, False),
    ("http://localhost:9999/w", True, True),
    ("http://localhost:9999/w", False, False),
])
def test_urls_must_be_https_without_credentials(settings, url, allow, ok):
    settings.DEBUG, settings.FEED_WEBHOOK_ALLOW_PRIVATE = allow, allow
    if ok:
        assert hooks.check_url(url) == url
    else:
        with pytest.raises(hooks.WebhookError):
            hooks.check_url(url)


def _resolving(monkeypatch, *addresses):
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses])


@pytest.mark.parametrize("addresses,ok", [
    (("93.184.216.34",), True),
    (("127.0.0.1",), False),
    (("10.1.2.3",), False),
    (("169.254.169.254",), False),  # cloud metadata
    (("93.184.216.34", "192.168.1.5"), False),  # any private answer fails the lot
    (("fe80::1",), False),
])
def test_every_resolved_address_must_be_global(monkeypatch, addresses, ok):
    _resolving(monkeypatch, *addresses)
    if ok:
        assert hooks.resolve("hooks.customer.example", 443) == addresses[0]
    else:
        with pytest.raises(hooks.DeliveryError, match="connection_refused"):
            hooks.resolve("hooks.customer.example", 443)


def test_private_addresses_only_in_local_development(monkeypatch, settings):
    _resolving(monkeypatch, "127.0.0.1")
    settings.DEBUG, settings.FEED_WEBHOOK_ALLOW_PRIVATE = True, True
    resolved = hooks.resolve("localhost", 9999)
    assert resolved == "127.0.0.1"
    settings.DEBUG = False  # the setting alone isn't enough
    with pytest.raises(hooks.DeliveryError):
        hooks.resolve("localhost", 9999)


def test_unresolvable_hosts_are_refused(monkeypatch):
    def fail(*a, **k):
        raise socket.gaierror("no such host")
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    with pytest.raises(hooks.DeliveryError, match="connection_refused"):
        hooks.resolve("nowhere.example", 443)


def test_the_subscription_id_is_derived_and_principal_scoped():
    one = hooks.key_for(1, URL, "status.update", {"service": "a"})
    again = hooks.key_for(1, URL, "status.update", {"service": "a"})
    assert again == one
    assert one != hooks.key_for(2, URL, "status.update", {"service": "a"})
    assert one[1].startswith("sub_")


def test_signatures_follow_standard_webhooks():
    body = b'{"x":1}'
    expected = base64.b64encode(hmac.new(b"k" * 32, b"msg_1.1700000000." + body, hashlib.sha256).digest()).decode()
    assert hooks.signature([SECRET], "msg_1", 1700000000, body) == f"v1,{expected}"
    assert hooks.signature([SECRET, OTHER], "msg_1", 1700000000, body).count("v1,") == 2


# --- subscribing ---

def test_a_new_endpoint_must_echo_the_challenge_once(acme, receiver):
    result = _subscribe(acme)
    assert result["id"].startswith("sub_")
    assert result["deliveryStatus"]["active"] is True
    [(url, message, headers, body)] = receiver.calls
    assert message["type"] == "verification"
    assert headers["X-MCP-Subscription-Id"] == result["id"]
    assert headers["webhook-id"].startswith("msg_verification_")
    assert FeedWebhookVerification.objects.filter(subscriber=acme, url=URL).exists()
    _subscribe(acme, arguments={"service": "checkout"})  # same principal and url: no second challenge
    assert len(receiver.calls) == 1


def test_an_endpoint_that_doesnt_echo_or_answer_is_refused(acme, receiver):
    receiver.echo = False
    with pytest.raises(hooks.WebhookError) as exc:
        _subscribe(acme)
    assert (exc.value.kind, exc.value.reason) == ("callback", "challenge_failed")
    assert not FeedWebhook.objects.exists()


def test_an_unreachable_endpoint_reports_a_category(acme, monkeypatch):
    def down(url, body, headers):
        raise hooks.DeliveryError("timeout")
    monkeypatch.setattr(hooks, "post", down)
    with pytest.raises(hooks.WebhookError) as exc:
        _subscribe(acme)
    assert exc.value.reason == "timeout"


def test_verification_is_rate_limited_per_host(acme, receiver, monkeypatch):
    monkeypatch.setattr(hooks, "VERIFY_LIMIT", (1, 600))
    receiver.echo = False
    with pytest.raises(hooks.WebhookError):
        _subscribe(acme)
    with pytest.raises(hooks.WebhookError, match="Too many verification attempts"):
        _subscribe(acme)
    assert len(receiver.calls) == 1


@pytest.mark.parametrize("kw,kind", [
    ({"name": "customer.reply"}, "not_found"),
    ({"arguments": {"severity": "P1"}}, "invalid"),
    ({"cursor": "nope"}, "invalid"),
    ({"url": "http://hooks.customer.example/w"}, "invalid"),
    ({"secret": "whsec_short"}, "invalid"),
])
def test_bad_subscriptions_are_refused(acme, receiver, kw, kind):
    args = {"name": "status.update", "arguments": None, "url": URL, "secret": SECRET, **kw}
    with pytest.raises(hooks.WebhookError) as exc:
        hooks.subscribe(acme, **args)
    assert exc.value.kind == kind


def test_ttl_is_granted_between_the_floor_and_a_day(acme, receiver):
    now = timezone.now()
    for ttl, expected in ((None, 3_600_000), (1, 300_000), (10**10, 86_400_000), (600_000, 600_000)):
        result = _subscribe(acme, ttl_ms=ttl)
        granted = (FeedWebhook.objects.get(sub_id=result["id"]).expires_at - now).total_seconds() * 1000
        assert abs(granted - expected) < 5_000, ttl


def test_a_refresh_rotates_the_secret_and_both_sign_for_a_while(acme, receiver):
    _subscribe(acme)
    _subscribe(acme, secret=OTHER)
    webhook = FeedWebhook.objects.get()
    assert (webhook.secret, webhook.previous_secret) == (OTHER, SECRET)
    assert hooks._headers(webhook, "msg_x", b"{}")["webhook-signature"].count("v1,") == 2
    later = timezone.now() + hooks.GRACE + timedelta(minutes=1)
    assert hooks._headers(webhook, "msg_x", b"{}", later)["webhook-signature"].count("v1,") == 1


def test_a_new_subscription_starts_from_now_unless_given_a_cursor(acme, receiver):
    _send(subject="before")
    _subscribe(acme)
    assert not FeedWebhookDelivery.objects.exists()
    FeedWebhook.objects.all().delete()
    _subscribe(acme, cursor="0")
    assert FeedWebhookDelivery.objects.count() == 1  # replayed from the cursor


def test_unsubscribe_removes_it_and_an_unknown_one_is_not_found(acme, receiver):
    _subscribe(acme)
    hooks.unsubscribe(acme, name="status.update", arguments=None, url=URL)
    assert not FeedWebhook.objects.exists()
    with pytest.raises(hooks.WebhookError) as exc:
        hooks.unsubscribe(acme, name="status.update", arguments=None, url=URL)
    assert exc.value.kind == "not_found"


# --- delivering ---

def _verify_signature(headers, body, secret=SECRET):
    key = base64.b64decode(secret.removeprefix("whsec_"))
    signed = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode() + body
    expected = "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return expected in headers["webhook-signature"].split()


def test_a_sent_update_is_queued_signed_and_delivered(acme, receiver):
    result = _subscribe(acme, arguments={"service": "checkout"})
    _send(service="search", subject="not this service")
    row = _send(service="checkout", subject="Update for you")
    [queued] = FeedWebhookDelivery.objects.all()
    assert hooks.attempt(queued) == "delivered"
    url, message, headers, body = receiver.calls[-1]
    assert url == URL
    assert message["name"] == "status.update"
    assert message["data"]["subject"] == "Update for you"
    assert message["data"]["case"] == row.case.number
    assert headers["X-MCP-Subscription-Id"] == result["id"]
    assert _verify_signature(headers, body)
    webhook = FeedWebhook.objects.get()
    assert webhook.cursor == queued.delivery_id
    assert webhook.last_delivery_at is not None


def test_failures_retry_with_backoff_then_give_up(acme, receiver):
    _subscribe(acme)
    _send()
    queued = FeedWebhookDelivery.objects.get()
    receiver.status = 503
    now = timezone.now()
    assert hooks.attempt(queued, now) == "retry"
    queued.refresh_from_db()
    assert queued.next_attempt_at == now + timedelta(minutes=1)
    assert queued.last_error == "http_5xx"
    for _ in range(hooks.MAX_ATTEMPTS - 1):
        hooks.attempt(queued, now)
    queued.refresh_from_db()
    assert queued.state == FeedWebhookDelivery.ABANDONED
    webhook = FeedWebhook.objects.get()
    assert (webhook.last_error, webhook.cursor) == ("http_5xx", queued.delivery_id)  # abandoned counts as done
    assert webhook.failed_since is not None


@pytest.mark.parametrize("status", [410, 413])
def test_gone_and_too_large_are_final(acme, receiver, status):
    _subscribe(acme)
    _send()
    receiver.status = status
    assert hooks.attempt(FeedWebhookDelivery.objects.get()) == FeedWebhookDelivery.ABANDONED


def test_the_retry_window_bounds_retries(acme, receiver):
    _subscribe(acme)
    _send()
    queued = FeedWebhookDelivery.objects.get()
    receiver.status = hooks.DeliveryError("connection_refused")
    start = timezone.now()
    hooks.attempt(queued, start)
    assert hooks.attempt(queued, start + hooks.RETRY_WINDOW) == FeedWebhookDelivery.ABANDONED


def test_repeated_failures_suspend_until_a_refresh(acme, receiver, monkeypatch):
    monkeypatch.setattr(hooks, "SUSPEND_AFTER", 2)
    _subscribe(acme)
    _send()
    _send(subject="second")
    receiver.status = 500
    for queued in FeedWebhookDelivery.objects.all():
        hooks.attempt(queued)
    webhook = FeedWebhook.objects.get()
    assert webhook.active is False
    assert _subscribe(acme)["deliveryStatus"]["active"] is True
    webhook.refresh_from_db()
    assert webhook.consecutive_failures == 0


def test_the_watermark_never_passes_an_undelivered_event(acme, receiver):
    _subscribe(acme)
    first, second = _send(subject="one"), _send(subject="two")
    queued = list(FeedWebhookDelivery.objects.order_by("delivery_id"))
    hooks.attempt(queued[1])  # the second arrives first
    webhook = FeedWebhook.objects.get()
    assert hooks.watermark(webhook) == queued[0].delivery_id - 1
    hooks.attempt(queued[0])
    assert hooks.watermark(webhook) == queued[1].delivery_id
    assert json.loads(receiver.calls[-1][3])["cursor"] == str(queued[0].delivery_id - 1)


def test_the_sweep_sends_due_deliveries_and_drops_expired_subscriptions(acme, receiver):
    _subscribe(acme)
    _send()
    counts = {"errors": 0}
    try:
        flags.set_provider_for_tests(flags.InMemoryProvider({}))
        hooks.run(timezone.now(), counts)
        assert FeedWebhookDelivery.objects.get().state == FeedWebhookDelivery.PENDING
        flags.set_provider_for_tests(flags.InMemoryProvider({hooks.FLAG: True}))
        hooks.run(timezone.now(), counts)
        assert counts["webhook_deliveries"] == 1
        hooks.run(timezone.now() + timedelta(days=2), counts)
    finally:
        flags.set_provider_for_tests(None)
    assert not FeedWebhook.objects.exists()


def test_a_broken_attempt_is_counted(acme, receiver, monkeypatch):
    _subscribe(acme)
    _send()
    monkeypatch.setattr(hooks, "attempt", lambda queued, now: (_ for _ in ()).throw(RuntimeError("boom")))
    counts = {"errors": 0}
    try:
        flags.set_provider_for_tests(flags.InMemoryProvider({hooks.FLAG: True}))
        hooks.run(timezone.now(), counts)
    finally:
        flags.set_provider_for_tests(None)
    assert counts["errors"] == 1


# --- the hardened transport ---

class FakePool:
    made = []

    def __init__(self, host, **kwargs):
        self.host, self.kwargs = host, kwargs
        FakePool.made.append(self)

    def request(self, method, path, body=None, headers=None, redirect=True, preload_content=True):
        self.sent = {"method": method, "path": path, "headers": headers, "redirect": redirect}
        if self.kwargs.get("raise_"):
            raise self.kwargs["raise_"]
        return type("R", (), {"status": 202, "data": b"accepted"})()

    def close(self):
        pass


def test_post_connects_to_the_checked_address_with_sni_and_no_redirects(monkeypatch):
    import urllib3
    _resolving(monkeypatch, "93.184.216.34")
    monkeypatch.setattr(FakePool, "made", [])
    monkeypatch.setattr(urllib3, "HTTPSConnectionPool", FakePool)
    status, data = hooks.post("https://hooks.customer.example:8443/in?x=1", b"{}", {"webhook-id": "m"})
    assert (status, data) == (202, b"accepted")
    pool = FakePool.made[0]
    assert pool.host == "93.184.216.34"
    assert pool.kwargs["server_hostname"] == "hooks.customer.example"
    assert pool.kwargs["assert_hostname"] == "hooks.customer.example"
    assert pool.kwargs["port"] == 8443
    assert pool.sent["redirect"] is False
    assert pool.sent["path"] == "/in?x=1"
    assert pool.sent["headers"]["Host"] == "hooks.customer.example:8443"


@pytest.mark.parametrize("error,category", [
    ("SSLError", "tls_error"), ("ConnectTimeoutError", "timeout"), ("NewConnectionError", "connection_refused"),
])
def test_post_reports_only_a_category(monkeypatch, error, category):
    import urllib3
    _resolving(monkeypatch, "93.184.216.34")
    exc_type = getattr(urllib3.exceptions, error)
    exc = exc_type(None, "detail") if error == "NewConnectionError" else exc_type("detail")

    class Failing(FakePool):
        def request(self, *a, **k):
            raise exc
    monkeypatch.setattr(urllib3, "HTTPSConnectionPool", Failing)
    with pytest.raises(hooks.DeliveryError) as raised:
        hooks.post(URL, b"{}", {})
    assert raised.value.category == category


def test_post_over_plain_http_in_local_development(monkeypatch, settings):
    import urllib3
    settings.DEBUG, settings.FEED_WEBHOOK_ALLOW_PRIVATE = True, True
    _resolving(monkeypatch, "127.0.0.1")
    monkeypatch.setattr(FakePool, "made", [])
    monkeypatch.setattr(urllib3, "HTTPConnectionPool", FakePool)
    assert hooks.post("http://localhost:9999/hook", b"{}", {})[0] == 202
    assert FakePool.made[0].host == "127.0.0.1"


# --- over MCP ---

def test_subscribe_and_unsubscribe_over_mcp(acme, receiver):
    from asgiref.sync import async_to_sync
    from mcp import Client
    from mcp.server.mcpserver import MCPServer
    from mcp.shared.exceptions import MCPError

    from incidents import mcp_events
    who = {"feed": acme.pk}
    server = MCPServer("t", extensions=[mcp_events.WatchEvents(lambda: who["feed"])])

    async def call(method, params):
        async with Client(server) as client:
            try:
                return await client.request(method, params)
            except MCPError as exc:
                return exc

    run = async_to_sync(call)
    delivery = mcp_events.WebhookDelivery(url=URL, secret=SECRET)
    result = run(mcp_events.SUBSCRIBE, mcp_events.SubscribeParams(name="status.update", delivery=delivery, ttl_ms=600_000))
    assert result.id.startswith("sub_")
    assert result.delivery_status["active"] is True
    bad = run(mcp_events.SUBSCRIBE, mcp_events.SubscribeParams(
        name="status.update", delivery=mcp_events.WebhookDelivery(url=URL, secret="whsec_x")))
    assert bad.code == -32602
    receiver.echo = False
    failed = run(mcp_events.SUBSCRIBE, mcp_events.SubscribeParams(
        name="status.update", delivery=mcp_events.WebhookDelivery(url="https://other.customer.example/h", secret=SECRET)))
    assert (failed.code, failed.data) == (-32027, {"reason": "challenge_failed"})
    push = run(mcp_events.SUBSCRIBE, mcp_events.SubscribeParams(
        name="status.update", delivery=mcp_events.WebhookDelivery(mode="push", url=URL, secret=SECRET)))
    assert push.code == mcp_events.UNSUPPORTED
    assert run(mcp_events.UNSUBSCRIBE, mcp_events.UnsubscribeParams(
        name="status.update", delivery=mcp_events.WebhookDelivery(url=URL))) is not None
    assert not FeedWebhook.objects.exists()
    who["feed"] = None
    denied = run(mcp_events.SUBSCRIBE, mcp_events.SubscribeParams(name="status.update", delivery=delivery))
    assert denied.code == mcp_events.FORBIDDEN
