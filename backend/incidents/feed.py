"""Status feeds (ADR-078): customers follow the updates Watch sends them.

A communication addressed `feed:<slug>` is recorded, when sent, as a `FeedDelivery` for that
subscriber. Subscribers read their entries in delivery order over `GET /api/feed/` or the MCP tool
`list_status_updates`, passing back the `next` cursor. An entry carries only what was sent, plus the
case number and service so the customer can refer to it.
"""
import re

from .models import OPEN_STAGES, FeedDelivery, FeedSubscriber

PREFIX = "feed:"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_LIMIT = 100


def is_feed(recipient: str) -> bool:
    return recipient.strip().lower().startswith(PREFIX)


def split(recipients) -> tuple[list[str], list[str]]:
    """(email addresses, feed slugs) from a recipient list."""
    emails, slugs = [], []
    for recipient in recipients:
        if is_feed(recipient):
            slugs.append(recipient.strip().lower()[len(PREFIX):])
        else:
            emails.append(recipient)
    return emails, slugs


def normalize(recipient: str) -> str:
    """`feed:<slug>` for an active subscriber, lowercased; ValueError otherwise."""
    slug = recipient.strip().lower()[len(PREFIX):]
    if not _SLUG.match(slug) or not FeedSubscriber.objects.filter(slug=slug, active=True).exists():
        raise ValueError(f"{PREFIX}{slug} is not an active status feed.")
    return PREFIX + slug


def check_scope(case, recipients) -> None:
    """Refuse a feed that doesn't cover the case's customer, so a feed can't be misaddressed."""
    _, slugs = split(recipients)
    for subscriber in FeedSubscriber.objects.filter(slug__in=slugs):
        if not subscriber.covers(case.customer):
            raise ValueError(f"{PREFIX}{subscriber.slug} doesn't cover customer "
                             f"{case.customer or '(none)'}; remove it or choose that customer's feed.")


def deliver(case, communication, revision, now) -> list[str]:
    """Record the sent revision on each feed it was addressed to. Returns the slugs delivered."""
    _, slugs = split(revision.recipients)
    kind = communication.purpose if case.stage in OPEN_STAGES else "resolved"
    delivered = []
    for subscriber in FeedSubscriber.objects.filter(slug__in=slugs, active=True):
        if subscriber.covers(case.customer):  # rechecked at send: a feed's customers may have changed
            FeedDelivery.objects.get_or_create(subscriber=subscriber, communication=communication,
                                               defaults={"revision": revision, "kind": kind, "delivered_at": now})
            delivered.append(subscriber.slug)
    return delivered


def entry(delivery) -> dict:
    case = delivery.communication.case
    return {
        "cursor": delivery.pk,
        "case": case.number,
        "service": case.service,
        "kind": delivery.kind,
        "subject": delivery.revision.subject,
        "body": delivery.revision.body,
        "sent_at": delivery.delivered_at.isoformat(),
    }


def updates_for(subscriber, after=0, limit=50) -> dict:
    """The subscriber's entries after `after`, oldest first, and the cursor to pass next time."""
    try:
        after = int(after) if after not in (None, "") else 0
        limit = int(limit) if limit not in (None, "") else 50
    except (TypeError, ValueError) as exc:
        raise ValueError("after and limit must be whole numbers.") from exc
    if after < 0 or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"after must be 0 or more and limit between 1 and {MAX_LIMIT}.")
    rows, more = page(subscriber, after, limit)
    return {"feed": subscriber.slug, "updates": [entry(r) for r in rows],
            "next": rows[-1].pk if rows else after, "has_more": more}


def page(subscriber, after, limit, *, service="", since=None) -> tuple[list, bool]:
    """The subscriber's deliveries after cursor `after`, oldest first, at most `limit`, and whether
    more are waiting. Optionally only one service's, or only those delivered at or after `since`."""
    rows = FeedDelivery.objects.filter(subscriber=subscriber, pk__gt=after)
    if service:
        rows = rows.filter(communication__case__service=service)
    if since is not None:
        rows = rows.filter(delivered_at__gte=since)
    rows = list(rows.select_related("communication__case", "revision").order_by("pk")[:limit + 1])
    return rows[:limit], len(rows) > limit


def latest_cursor(subscriber) -> int:
    """The cursor that means "from now": the subscriber's newest delivery, or 0."""
    last = FeedDelivery.objects.filter(subscriber=subscriber).order_by("-pk").values_list("pk", flat=True).first()
    return last or 0
