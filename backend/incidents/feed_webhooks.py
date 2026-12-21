"""Webhook delivery for status feeds (SEP-3415 webhook mode, ADR-083).

A feed subscriber can ask Watch to POST its `status.update` events to a URL it owns, instead of polling or
holding a stream open. Because the URL is chosen by someone outside Watch, this module follows the
specification's security requirements to the letter:

- **SSRF.** https only; the host is resolved at *every* delivery, every address must be globally routable,
  and Watch connects to the address it checked (the hostname still goes in `Host` and TLS SNI), so DNS can't
  be swapped between the check and the connection. Redirects are never followed. Private addresses are
  allowed only when `FEED_WEBHOOK_ALLOW_PRIVATE` is set in a DEBUG build (local development).
- **Anti-flooding.** No delivery until the receiver proves intent: a signed `verification` envelope whose
  `challenge` it must echo (compared in constant time), cached per (subscriber, url), rate-limited per host.
- **Signing.** Standard Webhooks: `webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<HMAC>` with the
  client's `whsec_` secret (Watch never makes one), plus `X-MCP-Subscription-Id`. After a rotation, both the
  new and the previous secret sign for an hour.
- **No oracle.** A failure is reported as a category (`connection_refused`, `timeout`, `tls_error`,
  `http_4xx`, `http_5xx`, `challenge_failed`), never the endpoint's response.

Delivery is at least once: the operations sweep POSTs each queued event, retries with backoff (at most five
attempts within about fifteen minutes; `410` and `413` are final), and suspends a subscription after repeated
failures until the client refreshes it. Each body carries a watermark `cursor`: every event at or before it
has been delivered or given up on, so a client can always resubscribe from the cursor it last received.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets as tokens
import socket
import time
from datetime import timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from . import feed, flags
from .models import FeedDelivery, FeedWebhook, FeedWebhookDelivery, FeedWebhookVerification

logger = logging.getLogger(__name__)

EVENT = "status.update"
FLAG = "mcp_events"
TTL_MS = (300_000, 3_600_000, 86_400_000)  # floor, default, ceiling (no "never expires" grant)
GRACE = timedelta(hours=1)                  # both secrets sign for this long after a rotation
MAX_ATTEMPTS = 5
RETRY_WINDOW = timedelta(minutes=15)
SUSPEND_AFTER = 10                          # consecutive failed attempts before delivery is suspended
MAX_BODY = 256 * 1024
TIMEOUT = 5
VERIFY_LIMIT = (5, 600)                     # verification POSTs per host per window (seconds)
CATEGORIES = ("connection_refused", "timeout", "tls_error", "http_4xx", "http_5xx", "challenge_failed")
_SECRET = re.compile(r"^whsec_([A-Za-z0-9+/]+={0,2})$")


class WebhookError(Exception):
    """A refusal with the spec's code: invalid (-32602), not_found (-32023), callback (-32027)."""

    def __init__(self, kind: str, message: str, reason: str = ""):
        super().__init__(message)
        self.kind, self.reason = kind, reason


class DeliveryError(Exception):
    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


# --- checks ---

def check_secret(secret) -> str:
    match = _SECRET.match(secret or "")
    try:
        raw = base64.b64decode(match.group(1), validate=True) if match else b""
    except ValueError:  # binascii.Error is a ValueError
        raw = b""
    if not 24 <= len(raw) <= 64:
        raise WebhookError("invalid", "delivery.secret must be whsec_ followed by base64 of 24 to 64 random bytes.")
    return secret


def _allow_private() -> bool:
    return bool(getattr(settings, "FEED_WEBHOOK_ALLOW_PRIVATE", False) and settings.DEBUG)


def check_url(url) -> str:
    parts = urlparse(url or "")
    local_http = parts.scheme == "http" and _allow_private()
    if (parts.scheme != "https" and not local_http) or not parts.hostname or parts.username or parts.password:
        raise WebhookError("invalid", "delivery.url must be an https URL with no credentials in it.")
    return url


def resolve(host: str, port: int) -> str:
    """The address to connect to: every address the host resolves to must be globally routable."""
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        raise DeliveryError("connection_refused") from exc
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        if not ip.is_global and not _allow_private():
            raise DeliveryError("connection_refused")
    return min(addresses)


def key_for(subscriber_id, url, name, arguments) -> tuple[str, str]:
    """(key hash, subscription id) over (principal, url, name, arguments) in canonical JSON."""
    canonical = json.dumps([f"feed:{subscriber_id}", url, name, arguments or {}], sort_keys=True,
                           separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    return digest, f"sub_{digest[:24]}"


# --- the hardened POST ---

def post(url: str, body: bytes, headers: dict) -> tuple[int, bytes]:
    """POST to a receiver over the SSRF-hardened path: (status, response body). DeliveryError otherwise."""
    import certifi
    import urllib3
    check_url(url)
    parts = urlparse(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    address = resolve(parts.hostname, port)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    common = {"port": port, "timeout": urllib3.Timeout(TIMEOUT), "retries": False, "maxsize": 1}
    if parts.scheme == "https":
        pool = urllib3.HTTPSConnectionPool(address, server_hostname=parts.hostname, assert_hostname=parts.hostname,
                                           cert_reqs="CERT_REQUIRED", ca_certs=certifi.where(), **common)
    else:
        pool = urllib3.HTTPConnectionPool(address, **common)
    try:
        response = pool.request("POST", path, body=body, headers={**headers, "Host": parts.netloc},
                                redirect=False, preload_content=True)
    except urllib3.exceptions.SSLError as exc:
        raise DeliveryError("tls_error") from exc
    except urllib3.exceptions.NewConnectionError as exc:  # a subclass of ConnectTimeoutError in urllib3 2.x
        raise DeliveryError("connection_refused") from exc
    except (urllib3.exceptions.ConnectTimeoutError, urllib3.exceptions.ReadTimeoutError) as exc:
        raise DeliveryError("timeout") from exc
    except urllib3.exceptions.HTTPError as exc:
        raise DeliveryError("connection_refused") from exc
    finally:
        pool.close()
    return response.status, response.data[:4096]


def _category(status: int) -> str:
    return "http_5xx" if status >= 500 else "http_4xx"


def signature(secret_values, message_id: str, timestamp: int, body: bytes) -> str:
    signed = f"{message_id}.{timestamp}.".encode() + body
    out = []
    for secret in secret_values:
        key = base64.b64decode(secret.removeprefix("whsec_"))
        out.append("v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode())
    return " ".join(out)


def _headers(webhook, message_id: str, body: bytes, now=None) -> dict:
    now = now or timezone.now()
    secrets = [webhook.secret]
    if webhook.previous_secret and webhook.rotated_at and now - webhook.rotated_at < GRACE:
        secrets.append(webhook.previous_secret)
    timestamp = int(time.time())
    return {"Content-Type": "application/json", "webhook-id": message_id, "webhook-timestamp": str(timestamp),
            "webhook-signature": signature(secrets, message_id, timestamp, body),
            "X-MCP-Subscription-Id": webhook.sub_id}


def _message_id(kind="evt") -> str:
    return f"msg_{kind}_{tokens.token_urlsafe(18).replace('-', '_')}"


# --- verification ---

def _verify(subscriber, url, secret, sub_id):
    if FeedWebhookVerification.objects.filter(subscriber=subscriber, url=url).exists():
        return
    host = urlparse(url).hostname
    count_key = f"feed-webhook-verify:{host}"
    cache.add(count_key, 0, VERIFY_LIMIT[1])
    if cache.incr(count_key) > VERIFY_LIMIT[0]:
        raise WebhookError("callback", "Too many verification attempts for this host; try again later.",
                           "challenge_failed")
    challenge = tokens.token_urlsafe(24)
    body = json.dumps({"type": "verification", "challenge": challenge}).encode()
    probe = FeedWebhook(secret=secret, sub_id=sub_id)
    try:
        status, reply = post(url, body, _headers(probe, _message_id("verification"), body))
    except DeliveryError as exc:
        raise WebhookError("callback", "The webhook endpoint couldn't be reached.", exc.category) from exc
    try:
        echoed = json.loads(reply or b"{}").get("challenge", "") if 200 <= status < 300 else ""
    except (ValueError, AttributeError):
        echoed = ""
    if not hmac.compare_digest(str(echoed), challenge):
        raise WebhookError("callback", "The webhook endpoint didn't echo the verification challenge.",
                           "challenge_failed")
    FeedWebhookVerification.objects.get_or_create(subscriber=subscriber, url=url)


# --- subscribe / unsubscribe ---

def _arguments(arguments) -> dict:
    arguments = arguments or {}
    if set(arguments) - {"service"} or not all(isinstance(v, str) for v in arguments.values()):
        raise WebhookError("invalid", "status.update takes one optional string argument: service.")
    return arguments


def _matches(webhook, delivery) -> bool:
    service = (webhook.arguments or {}).get("service")
    return not service or delivery.communication.case.service == service


def _ttl(ttl_ms) -> timedelta:
    granted = TTL_MS[1] if ttl_ms is None else min(max(int(ttl_ms), TTL_MS[0]), TTL_MS[2])
    return timedelta(milliseconds=granted)


def subscribe(subscriber, *, name, arguments, url, secret, cursor=None, ttl_ms=None) -> dict:
    """Create or refresh a webhook subscription (idempotent on the key); verifies a new endpoint first."""
    if name != EVENT:
        raise WebhookError("not_found", f"No event type {name!r} with webhook delivery; see events/list.")
    arguments, url, secret = _arguments(arguments), check_url(url), check_secret(secret)
    if cursor is not None and not str(cursor).isdigit():
        raise WebhookError("invalid", "This cursor isn't one Watch issued; start again with a null cursor.")
    key_hash, sub_id = key_for(subscriber.pk, url, name, arguments)
    _verify(subscriber, url, secret, sub_id)
    with transaction.atomic():
        webhook = _upsert(subscriber, key_hash, sub_id, name=name, arguments=arguments, url=url, secret=secret,
                          cursor=cursor, ttl_ms=ttl_ms)
    return {"id": sub_id, "refreshBefore": webhook.expires_at.isoformat(), "cursor": str(watermark(webhook)),
            "truncated": False, "deliveryStatus": status_of(webhook)}


def _upsert(subscriber, key_hash, sub_id, *, name, arguments, url, secret, cursor, ttl_ms):
    """Create a subscription (or revive a lapsed one from `cursor`), or refresh a live one."""
    now = timezone.now()
    webhook = FeedWebhook.objects.select_for_update().filter(key_hash=key_hash).first()
    live = webhook is not None and webhook.expires_at > now
    if not live:
        webhook = webhook or FeedWebhook(subscriber=subscriber, url=url, name=name, arguments=arguments,
                                         key_hash=key_hash, sub_id=sub_id)
        webhook.cursor = int(cursor) if cursor is not None else feed.latest_cursor(subscriber)
    elif secret != webhook.secret:
        webhook.previous_secret, webhook.rotated_at = webhook.secret, now
    if not webhook.active:  # a refresh is the client's liveness signal: resume a suspended subscription
        webhook.consecutive_failures = 0
    webhook.secret, webhook.expires_at, webhook.active = secret, now + _ttl(ttl_ms), True
    webhook.save()
    if not live:
        backlog = FeedDelivery.objects.filter(subscriber=subscriber, pk__gt=webhook.cursor)
        for delivery in backlog.select_related("communication__case")[:100]:
            if _matches(webhook, delivery):
                _queue(webhook, delivery)
    return webhook


def unsubscribe(subscriber, *, name, arguments, url) -> None:
    key_hash, _ = key_for(subscriber.pk, url, name, arguments or {})
    if not FeedWebhook.objects.filter(key_hash=key_hash).delete()[0]:
        raise WebhookError("not_found", "No such webhook subscription.")


def status_of(webhook) -> dict:
    status = {"active": webhook.active,
              "lastDeliveryAt": webhook.last_delivery_at.isoformat() if webhook.last_delivery_at else None,
              "lastError": webhook.last_error or None}
    if webhook.failed_since:
        status["failedSince"] = webhook.failed_since.isoformat()
    return status


# --- the queue ---

def _queue(webhook, delivery):
    FeedWebhookDelivery.objects.get_or_create(webhook=webhook, delivery=delivery,
                                              defaults={"message_id": _message_id()})


def enqueue(delivery):
    """Queue a new feed delivery for its subscriber's live webhooks (called when a communication is sent)."""
    now = timezone.now()
    for webhook in FeedWebhook.objects.filter(subscriber_id=delivery.subscriber_id, name=EVENT, expires_at__gt=now):
        if _matches(webhook, delivery):
            _queue(webhook, delivery)


def watermark(webhook) -> int:
    """Every delivery at or before this position has been delivered or given up on."""
    pending = (webhook.deliveries.filter(state=FeedWebhookDelivery.PENDING)
               .order_by("delivery_id").values_list("delivery_id", flat=True).first())
    if pending is not None:
        return max(pending - 1, 0)
    done = (webhook.deliveries.exclude(state=FeedWebhookDelivery.PENDING)
            .order_by("-delivery_id").values_list("delivery_id", flat=True).first())
    return max(webhook.cursor, done or 0)


def _body(webhook, queued) -> bytes:
    from .mcp_events import SOURCES
    occurrence = SOURCES[EVENT].occurrence(queued.delivery)
    return json.dumps({**occurrence, "cursor": str(watermark(webhook))}, separators=(",", ":"))[:MAX_BODY].encode()


def attempt(queued, now=None) -> str:
    """Try one queued delivery: delivered, retry or abandoned."""
    now = now or timezone.now()
    webhook = queued.webhook
    body = _body(webhook, queued)
    queued.attempts += 1
    queued.first_attempt_at = queued.first_attempt_at or now
    try:
        status, _ = post(webhook.url, body, _headers(webhook, queued.message_id, body, now))
        error = "" if 200 <= status < 300 else _category(status)
        final = status in (410, 413)
    except DeliveryError as exc:
        error, final = exc.category, False
    if not error:
        queued.state, queued.last_error = FeedWebhookDelivery.DELIVERED, ""
        webhook.last_delivery_at, webhook.last_error, webhook.failed_since = now, "", None
        webhook.consecutive_failures = 0
    else:
        queued.last_error = error
        webhook.last_error, webhook.failed_since = error, webhook.failed_since or now
        webhook.consecutive_failures += 1
        out_of_time = now - queued.first_attempt_at >= RETRY_WINDOW
        if final or queued.attempts >= MAX_ATTEMPTS or out_of_time:
            queued.state = FeedWebhookDelivery.ABANDONED
        else:
            queued.next_attempt_at = now + timedelta(minutes=2 ** (queued.attempts - 1))
        if webhook.consecutive_failures >= SUSPEND_AFTER:
            webhook.active = False
    queued.save()
    webhook.cursor = watermark(webhook)
    webhook.save(update_fields=["last_delivery_at", "last_error", "failed_since", "consecutive_failures", "active",
                                "cursor"])
    return queued.state if queued.state != FeedWebhookDelivery.PENDING else "retry"


def run(now, counts):
    """The operations sweep's share: drop expired subscriptions, then send what's due (Events is Beta)."""
    if not flags.is_enabled(FLAG, default=False):
        return
    FeedWebhook.objects.filter(expires_at__lte=now).delete()
    due = (FeedWebhookDelivery.objects.filter(state=FeedWebhookDelivery.PENDING, next_attempt_at__lte=now,
                                              webhook__active=True, webhook__expires_at__gt=now)
           .select_related("webhook", "delivery__communication__case", "delivery__revision"))
    for queued in due[:100]:
        try:
            outcome = attempt(queued, now)
        except Exception:
            logger.exception("feed webhook delivery %s failed", queued.pk)
            counts["errors"] += 1
            continue
        if outcome == FeedWebhookDelivery.DELIVERED:
            counts["webhook_deliveries"] = counts.get("webhook_deliveries", 0) + 1
