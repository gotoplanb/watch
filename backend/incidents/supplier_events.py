"""Supplier events in (F-085 flow 2, ADR-082): Watch follows suppliers that publish MCP Events.

For each active `SupplierFeed`, the operations sweep polls the supplier's MCP server (`events/poll`,
SEP-3415) and turns every event into a supplier signal through `automation.receive_signal`, the same path
a supplier's webhook or email takes. `ServiceDependency` fans it out to the customers who depend on that
supplier; a signal for a scope already being assessed is evidence there (ADR-060), and a recovery attaches
to its condition, never resolves anything (ADR-059).

- One generic adapter for every supplier that speaks the protocol: nothing vendor-specific (ADR-049).
- The first poll starts from now (no backfill). The cursor is saved after the signals are recorded, so
  delivery is at-least-once; the event's `eventId` makes a repeat a duplicate, not a second signal.
- The supplier's payload is untrusted text from outside: it becomes the signal's data, never instructions.
- Behind the `supplier_events` flag, default off: the Events extension is Beta, so following a supplier
  this way is never on the critical path; suppliers' webhooks and email still work as before.
"""
import json
import logging
import os
from datetime import timedelta
from urllib.parse import urlparse

import anyio
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import automation, flags
from .mcp_events import POLL, PollParams
from .models import SupplierFeed

logger = logging.getLogger(__name__)

FLAG = "supplier_events"
MAX_PAGES = 5                 # pages drained per sweep when the supplier says hasMore
POLL_MS = (5_000, 60_000)     # floor and default for the supplier's recommended interval
BACKOFF = timedelta(minutes=5)
MAX_SIGNAL = 4000             # characters of payload carried into the signal text
RECOVERED = {"resolved", "recovered", "ok", "operational"}


def _check_url(url: str) -> str:
    """https only; plain http only to localhost in development."""
    parts = urlparse(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and local and settings.DEBUG):
        raise ValueError(f"Supplier feeds must use https: {url}")
    return url


def _client(feed):
    from mcp import Client
    from mcp.client.oauth import BearerAuth
    token = os.environ.get(feed.token_env, "") if feed.token_env else ""
    if feed.token_env and not token:
        raise ValueError(f"{feed.token_env} isn't set, so feed {feed.name} can't authenticate.")
    return Client(_check_url(feed.url), auth=BearerAuth(token) if token else None)


async def _poll(feed) -> tuple[list[dict], str | None, int, bool]:
    """(events, cursor, next poll in ms, truncated) after draining up to MAX_PAGES."""
    events, cursor, truncated, next_ms = [], feed.cursor or None, False, POLL_MS[1]
    async with _client(feed) as client:
        for _ in range(MAX_PAGES):
            result = await client.request(POLL, PollParams(name=feed.event, arguments=feed.arguments or None,
                                                           cursor=cursor))
            events += result.events
            cursor, truncated = result.cursor, truncated or result.truncated
            next_ms = result.next_poll_ms
            if not result.has_more:
                break
    return events, cursor, next_ms, truncated


def signal_for(feed, occurrence: dict) -> dict:
    """The intake fields for one supplier event."""
    data = occurrence.get("data") or {}
    title = str(data.get(feed.title_field) or f"{feed.supplier}: {occurrence.get('name', feed.event)}")[:512]
    state = str(data.get(feed.state_field, "")).lower() if feed.state_field else ""
    url = str(data.get("url") or "")
    return {
        "title": title,
        "source": f"supplier-feed:{feed.name}",
        "signal": json.dumps(data, sort_keys=True, default=str)[:MAX_SIGNAL],
        "supplier": feed.supplier,
        "source_event_id": f"{feed.name}:{occurrence['eventId']}",
        "payload": {"supplier_event": occurrence},
        "correlation_key": str(data.get(feed.correlation_field, "")) if feed.correlation_field else "",
        "state": "resolved" if state in RECOVERED else "active",
        "evidence_url": url if url.startswith("https://") else "",
    }


def poll_feed(pk, now=None) -> int | None:
    """Poll one supplier and record its events as signals: the number recorded, or None when the poll
    failed, which is recorded on the feed and backed off. The network call runs outside any database
    transaction; each signal is recorded in its own."""
    now = now or timezone.now()
    feed = SupplierFeed.objects.get(pk=pk)
    try:
        events, cursor, next_ms, truncated = anyio.run(_poll, feed)
    except Exception as exc:  # the supplier is down, refuses us, or isn't speaking the protocol
        logger.warning("supplier feed %s failed: %s", feed.name, exc)
        SupplierFeed.objects.filter(pk=pk).update(last_error=str(exc)[:1000], last_polled_at=now,
                                                  next_poll_at=now + BACKOFF)
        return None
    for occurrence in events:
        with transaction.atomic():
            automation.receive_signal(**signal_for(feed, occurrence))
    note = "The supplier reported a gap: some events may have been missed." if truncated else ""
    SupplierFeed.objects.filter(pk=pk).update(
        cursor=cursor or "", last_polled_at=now, last_error=note,
        next_poll_at=now + timedelta(milliseconds=max(next_ms or POLL_MS[1], POLL_MS[0])))
    return len(events)


def due(now):
    from django.db.models import Q
    return (SupplierFeed.objects.filter(active=True)
            .filter(Q(next_poll_at__isnull=True) | Q(next_poll_at__lte=now)).values_list("pk", flat=True))


def run(now, counts):
    """The operations sweep's share: poll the suppliers that are due, while the flag is on."""
    if not flags.is_enabled(FLAG, default=False):
        return
    for pk in due(now)[:20]:
        try:
            recorded = poll_feed(pk, now)
        except Exception:  # a bad event or a database error: count it, and keep going with the next feed
            logger.exception("supplier feed %s failed while recording signals", pk)
            recorded = None
        if recorded is None:
            counts["errors"] += 1
        else:
            counts["supplier_signals"] = counts.get("supplier_signals", 0) + recorded
