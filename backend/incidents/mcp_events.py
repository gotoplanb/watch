"""MCP Events over status feeds (ADR-078 §6; SEP-3415, `io.modelcontextprotocol/events`).

The Events extension is accepted (Final) but the extension itself is still Beta, so this surface is
behind the `mcp_events` flag, default off, read when the MCP process starts. It never replaces the
stable path (`GET /api/feed/`, `list_status_updates`): it reads the same `FeedDelivery` rows, and
only changes how a subscriber learns there is something new.

One event type, `status.update`: a communication sent to the subscriber's feed. Delivery by poll
(`events/poll`) and push (`events/stream`); webhook delivery is not offered (it needs callback
verification and SSRF guards first). Only a `wf_` feed subscriber may subscribe; the customer scope
comes from its record. A cursor is the delivery id as a string; `null` starts from now.
"""
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import anyio
from asgiref.sync import sync_to_async
from django.utils import timezone
from mcp import Method
from mcp.server.extension import Extension
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS, NotificationParams, RequestParams, Result
from pydantic import Field

from . import feed, flags
from .models import FeedSubscriber

IDENTIFIER = "io.modelcontextprotocol/events"
FLAG = "mcp_events"
EVENT = "status.update"
SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"
NOT_FOUND, FORBIDDEN = -32023, -32024  # SEP-3415's general-purpose codes

POLL_MS = 30_000           # recommended poll interval
MAX_EVENTS = 50            # default and ceiling for one poll batch
HEARTBEAT_MS = (5_000, 30_000, 60_000)  # floor, default, ceiling for push heartbeats
STREAM_CHECK_SECONDS = 2.0  # how often an open stream looks for new deliveries
STREAM_MAX_SECONDS = 900    # a stream ends itself after this; the client reconnects with its cursor

DESCRIPTOR = {
    "name": EVENT,
    "title": "Status update",
    "description": "Fires when Watch sends a status update to your feed: the update you would otherwise get "
                   "by email, with the case number and service so you can refer to it.",
    "delivery": ["poll", "push"],
    "inputSchema": {
        "type": "object",
        "properties": {"service": {"type": "string", "description": "Only updates about this service."}},
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {
            "case": {"type": "string"},
            "service": {"type": "string"},
            "kind": {"type": "string", "enum": ["initial", "update", "resolved"]},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "sent_at": {"type": "string", "format": "date-time"},
            "request": {
                "type": "object",
                "description": "Present when Watch asks you to check your own systems and answer (ADR-079).",
                "properties": {"verify": {"type": "string", "enum": ["impact", "recovery"]},
                               "request_id": {"type": "string"}},
            },
        },
        "required": ["case", "kind", "subject", "body", "sent_at"],
    },
}


class ListParams(RequestParams):
    cursor: str | None = None


class ListResult(Result):
    result_type: str = "complete"
    events: list[dict[str, Any]]


class SubscriptionParams(RequestParams):
    name: str
    arguments: dict[str, Any] | None = None
    cursor: str | None = None
    max_age_ms: int | None = Field(default=None, ge=0)


class PollParams(SubscriptionParams):
    max_events: int | None = Field(default=None, ge=1)


class PollResult(Result):
    result_type: str = "complete"
    events: list[dict[str, Any]]
    cursor: str
    truncated: bool = False
    has_more: bool = False
    next_poll_ms: int = POLL_MS


class StreamParams(SubscriptionParams):
    heartbeat_ms: int | None = Field(default=None, ge=1)


class StreamResult(Result):
    result_type: str = "complete"


class ActiveParams(NotificationParams):
    cursor: str
    truncated: bool = False
    heartbeat_ms: int


class EventParams(NotificationParams):
    event_id: str
    name: str
    timestamp: str
    data: dict[str, Any]
    cursor: str


class HeartbeatParams(NotificationParams):
    cursor: str


LIST = Method("events/list", ListParams, ListResult)
POLL = Method("events/poll", PollParams, PollResult, name_param="name")
STREAM = Method("events/stream", StreamParams, StreamResult, name_param="name")
ACTIVE = Method("notifications/events/active", ActiveParams)
OCCURRED = Method("notifications/events/event", EventParams)
HEARTBEAT = Method("notifications/events/heartbeat", HeartbeatParams)


def occurrence(delivery) -> dict[str, Any]:
    """An EventOccurrence for one feed delivery. Its id is stable, so a client can deduplicate."""
    data = feed.entry(delivery)
    data.pop("cursor")
    return {"eventId": f"feed-delivery-{delivery.pk}", "name": EVENT,
            "timestamp": delivery.delivered_at.isoformat(), "data": data}


def _subscription(params: SubscriptionParams) -> tuple[str, int | None]:
    """(service filter, numeric cursor or None) for a valid subscription; MCPError otherwise."""
    if params.name != EVENT:
        raise MCPError(NOT_FOUND, f"No event type {params.name!r}; see events/list.", {"kind": "event"})
    arguments = params.arguments or {}
    unknown = set(arguments) - {"service"}
    service = arguments.get("service", "")
    if unknown or not isinstance(service, str):
        raise MCPError(INVALID_PARAMS, "status.update takes one optional argument: service (a string).")
    if params.cursor is not None and not params.cursor.isdigit():
        raise MCPError(INVALID_PARAMS, "This cursor isn't one Watch issued; start again with a null cursor.")
    return service, int(params.cursor) if params.cursor is not None else None


def _since(params: SubscriptionParams):
    return timezone.now() - timedelta(milliseconds=params.max_age_ms) if params.max_age_ms else None


class StatusEvents(Extension):
    """The Events extension, serving `status.update` to the feed subscriber of each request.

    `subscriber_id` returns the current request's feed subscriber id (or None): the MCP auth
    middleware's contextvar, passed in so this module doesn't import the server."""

    identifier = IDENTIFIER

    def __init__(self, subscriber_id):
        self._subscriber_id = subscriber_id

    def methods(self):
        return [LIST.server_binding(self.list), POLL.server_binding(self.poll), STREAM.server_binding(self.stream)]

    @asynccontextmanager
    async def extension_lifespan(self):
        """An event set when the server stops, so open streams end at once instead of at their next check."""
        stopping = anyio.Event()
        try:
            yield stopping
        finally:
            stopping.set()

    def _subscriber(self) -> FeedSubscriber:
        pk = self._subscriber_id()
        subscriber = FeedSubscriber.objects.filter(pk=pk, active=True).first() if pk else None
        if subscriber is None:
            raise MCPError(FORBIDDEN, "Events are for status-feed subscribers; connect with your feed's wf_ key.")
        return subscriber

    async def list(self, ctx, params: ListParams) -> ListResult:
        await sync_to_async(self._subscriber, thread_sensitive=True)()
        return ListResult(events=[DESCRIPTOR])

    async def poll(self, ctx, params: PollParams) -> PollResult:
        return await sync_to_async(self._poll, thread_sensitive=True)(params)

    def _poll(self, params: PollParams) -> PollResult:
        subscriber = self._subscriber()
        service, cursor = _subscription(params)
        if cursor is None:  # null starts from now: no events, a fresh cursor
            return PollResult(events=[], cursor=str(feed.latest_cursor(subscriber)))
        limit = min(params.max_events or MAX_EVENTS, MAX_EVENTS)
        rows, more = feed.page(subscriber, cursor, limit, service=service, since=_since(params))
        # The cursor moves past filtered-out deliveries too, so a quiet filter doesn't re-scan them.
        end = rows[-1].pk if rows else max(cursor, feed.latest_cursor(subscriber))
        return PollResult(events=[occurrence(r) for r in rows], cursor=str(end), has_more=more)

    async def stream(self, ctx, params: StreamParams) -> StreamResult:
        subscriber, service, cursor = await sync_to_async(self._open, thread_sensitive=True)(params)
        heartbeat_ms = min(max(params.heartbeat_ms or HEARTBEAT_MS[1], HEARTBEAT_MS[0]), HEARTBEAT_MS[2])
        meta = {SUBSCRIPTION_ID: ctx.request_id}
        await ctx.session.notify(ACTIVE, ActiveParams(cursor=str(cursor), heartbeat_ms=heartbeat_ms, _meta=meta))
        stopping = ctx.extension_state(self)
        started = last_sent = time.monotonic()
        next_page = sync_to_async(self._next, thread_sensitive=True)
        while time.monotonic() - started < STREAM_MAX_SECONDS and not stopping.is_set():
            rows, cursor = await next_page(subscriber, cursor, service, _since(params))
            for row in rows:
                event = occurrence(row)
                await ctx.session.notify(OCCURRED, EventParams(
                    event_id=event["eventId"], name=EVENT, timestamp=event["timestamp"], data=event["data"],
                    cursor=str(row.pk), _meta=meta))
                last_sent = time.monotonic()
            if time.monotonic() - last_sent >= heartbeat_ms / 1000:
                await ctx.session.notify(HEARTBEAT, HeartbeatParams(cursor=str(cursor), _meta=meta))
                last_sent = time.monotonic()
            # Deliveries are written by another process, so check the database every few seconds,
            # waking early only when the server is stopping.
            with anyio.move_on_after(STREAM_CHECK_SECONDS):
                await stopping.wait()
        return StreamResult(_meta=meta)

    def _open(self, params: StreamParams):
        subscriber = self._subscriber()
        service, cursor = _subscription(params)
        return subscriber, service, feed.latest_cursor(subscriber) if cursor is None else cursor

    @staticmethod
    def _next(subscriber, cursor, service, since):
        rows, _ = feed.page(subscriber, cursor, MAX_EVENTS, service=service, since=since)
        # Advance past filtered-out deliveries as well, so the heartbeat's cursor reflects what was checked.
        end = rows[-1].pk if rows else max(cursor, feed.latest_cursor(subscriber))
        return rows, end


def extensions(subscriber_id) -> list[Extension]:
    """The extensions the MCP server offers: Events only while the `mcp_events` flag is on."""
    return [StatusEvents(subscriber_id)] if flags.is_enabled(FLAG, default=False) else []
