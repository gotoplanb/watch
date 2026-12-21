"""Status feeds (ADR-078): customers follow the updates Watch sends them.

A communication addressed `feed:<slug>` is recorded, when sent, as a `FeedDelivery` for that
subscriber. Subscribers read their entries in delivery order over `GET /api/feed/` or the MCP tool
`list_status_updates`, passing back the `next` cursor. An entry carries only what was sent, plus the
case number and service so the customer can refer to it.
"""
import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import events
from .assessments import append
from .models import OPEN_STAGES, Case, CaseStage, FeedDelivery, FeedReply, FeedSubscriber

PREFIX = "feed:"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_LIMIT = 100
MAX_BODY = 4000          # characters in one reply
MAX_REPLIES_PER_HOUR = 60  # per subscriber, across its cases (ADR-079: bounded, like ADR-027)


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
            row, created = FeedDelivery.objects.get_or_create(
                subscriber=subscriber, communication=communication,
                defaults={"revision": revision, "kind": kind, "delivered_at": now})
            if created:
                from . import feed_webhooks
                feed_webhooks.enqueue(row)  # ADR-083: subscribers that asked for webhook delivery
            delivered.append(subscriber.slug)
    return delivered


def entry(delivery) -> dict:
    case = delivery.communication.case
    request = ({"request": {"verify": delivery.revision.verify, "request_id": str(delivery.communication_id),
                            "answered": _answered(delivery)}}
               if delivery.revision.verify else {})
    return {**request,
        "cursor": delivery.pk,
        "case": case.number,
        "service": case.service,
        "kind": delivery.kind,
        "subject": delivery.revision.subject,
        "body": delivery.revision.body,
        "sent_at": delivery.delivered_at.isoformat(),
    }


def _answered(delivery):
    """This feed's latest answer to the delivery's request, so a subscriber sees what it already said."""
    reply = (FeedReply.objects.filter(subscriber_id=delivery.subscriber_id, request_id=delivery.communication_id,
                                      kind=FeedReply.ANSWER).order_by("-created_at", "-pk").first())
    return {"verdict": reply.verdict, "at": reply.created_at.isoformat()} if reply else None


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


# --- the customer writes back (ADR-079) ---

def _bounded(subscriber, body) -> str:
    body = (body or "").strip()
    if len(body) > MAX_BODY:
        raise ValueError(f"Keep it to {MAX_BODY} characters.")
    recent = FeedReply.objects.filter(subscriber=subscriber,
                                      created_at__gte=timezone.now() - timedelta(hours=1)).count()
    if recent >= MAX_REPLIES_PER_HOUR:
        raise ValueError(f"That's {MAX_REPLIES_PER_HOUR} replies in the last hour; wait a little, "
                         "or tell the Watch team through your usual contact.")
    return body


def reply_json(reply) -> dict:
    """One reply as every interface returns it (API, MCP, wt: ADR-080)."""
    return {"id": reply.pk, "case": reply.case.number, "kind": reply.kind, "verify": reply.verify,
            "verdict": reply.verdict, "body": reply.body, "at": reply.created_at.isoformat()}


def case_on_feed(subscriber, number: str) -> Case:
    """A case that was sent to this subscriber's feed; LookupError for any other (no hint it exists)."""
    delivery = (FeedDelivery.objects.filter(subscriber=subscriber,
                                            communication__case__number=(number or "").strip().upper())
                .select_related("communication__case").first())
    if delivery is None:
        raise LookupError(f"No case {number!r} on your feed.")
    return delivery.communication.case


def _record(subscriber, case, kind, body, *, request=None, verify="", verdict=""):
    reply = FeedReply.objects.create(subscriber=subscriber, case=case, request=request, kind=kind,
                                     verify=verify, verdict=verdict, body=body)
    who = f"{PREFIX}{subscriber.slug}"
    if kind == FeedReply.ANSWER:
        summary = f"{subscriber.name} answered the {verify} check: {verdict.replace('_', ' ')}."
    else:
        summary = f"{subscriber.name} sent a message."
    append(case, "customer_" + kind, summary + (f"\n\n{body}" if body else ""), who,
           {"subscriber": subscriber.slug, "reply_id": reply.pk, "request_id": str(request.pk) if request else "",
            "verify": verify, "verdict": verdict, "customer_reported": True})
    payload = {"case": case.number, "subscriber": subscriber.slug, "kind": kind, "verify": verify,
               "verdict": verdict, "reply_id": reply.pk}
    transaction.on_commit(lambda: events.emit("case.customer_reported", payload))
    return reply


@transaction.atomic
def answer(subscriber, request_id: str, verdict: str, details: str = ""):
    """Answer a verification request that was sent to this feed: impact (affected | not_affected) or
    recovery (recovered | still_affected). A later answer to the same request supersedes the earlier."""
    delivery = (FeedDelivery.objects.filter(subscriber=subscriber, communication_id=_uuid(request_id))
                .select_related("communication__case", "revision").first())
    if delivery is None or not delivery.revision.verify:
        raise LookupError(f"No verification request {request_id!r} on your feed.")
    verify = delivery.revision.verify
    allowed = FeedReply.VERDICTS[verify]
    verdict = (verdict or "").strip().lower()
    if verdict not in allowed:
        raise ValueError(f"For a {verify} check, answer {' or '.join(allowed)}.")
    case = Case.objects.select_for_update().get(pk=delivery.communication.case_id)
    reply = _record(subscriber, case, FeedReply.ANSWER, _bounded(subscriber, details),
                    request=delivery.communication, verify=verify, verdict=verdict)
    if verdict == "still_affected" and case.stage not in OPEN_STAGES:
        _reopen_as_signal(subscriber, case, reply)
    if verdict == "affected" and case.stage == CaseStage.ASSESSING and not case.promoted_at:
        _open_incident(subscriber, case, reply)
    return reply


CUSTOMER_SEVERITY = "P4"  # ADR-079 §7: a customer-confirmed incident starts low; a person raises it


def _open_incident(subscriber, case, reply):
    """The customer confirms impact: open the incident (ADR-079 §7). It starts at P4 unless a person or a
    policy has already classified the case; T1 raises it if the customer's impact warrants."""
    from . import assessments
    if not case.automation_policy_id and not case.history.filter(kind="impact_classified").exists():
        case.severity = CUSTOMER_SEVERITY
        case.save(update_fields=["severity", "updated_at"])
        append(case, "impact_classified", f"{subscriber.name} confirmed impact on its feed; starting at "
               f"{CUSTOMER_SEVERITY} until a responder classifies it.", f"{PREFIX}{subscriber.slug}",
               {"severity": CUSTOMER_SEVERITY, "impact": case.impact, "reply_id": reply.pk})
    assessments.promote(case.pk, actor=f"{PREFIX}{subscriber.slug}",
                        reason=f"{subscriber.name} confirmed impact: {reply.body[:300] or 'affected'}",
                        policy_reason=f"customer-confirmed impact on feed:{subscriber.slug} (ADR-079)")


@transaction.atomic
def message(subscriber, number: str, body: str):
    """A message on a case sent to this feed: information, or a question for the Watch team."""
    case = case_on_feed(subscriber, number)
    body = _bounded(subscriber, body)
    if not body:
        raise ValueError("Say something: the message is empty.")
    return _record(subscriber, case, FeedReply.MESSAGE, body)


def _reopen_as_signal(subscriber, case, reply):
    """The customer says it isn't over after we resolved: a related signal opens a new assessment for
    the same customer and service, linked to this case (ADR-079 §4, ADR-060), never a silent reopen."""
    from . import assessments, services
    new, _ = assessments.receive(
        title=f"{subscriber.name} still affected after {case.number}", source="customer",
        signal=f"{subscriber.name} reports they are still affected after {case.number} was resolved.",
        customer=case.customer, service=case.service, supplier=case.supplier,
        source_event_id=f"feed-reply-{reply.pk}", actor=f"{PREFIX}{subscriber.slug}")
    services.link_records(new, case, kind="relates_to", actor=f"{PREFIX}{subscriber.slug}")
    append(case, "related_signal", f"{subscriber.name} is still affected; opened {new.number}.",
           f"{PREFIX}{subscriber.slug}", {"case": new.number, "reply_id": reply.pk})


def _uuid(value):
    import uuid
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def verification(case) -> list[dict]:
    """Per subscriber, the latest answer to each kind of check on this case: what each customer says
    about impact and recovery, or nothing yet (ADR-079 §4: recorded, not blocking)."""
    latest = {}
    for reply in case.feed_replies.filter(kind=FeedReply.ANSWER).select_related("subscriber"):
        latest[(reply.subscriber.slug, reply.verify)] = reply
    asked = (FeedDelivery.objects.filter(communication__case=case).exclude(revision__verify="")
             .select_related("subscriber", "revision"))
    out = {}
    for delivery in asked:
        row = out.setdefault(delivery.subscriber.slug, {"feed": delivery.subscriber.slug, "impact": None,
                                                        "recovery": None})
        reply = latest.get((delivery.subscriber.slug, delivery.revision.verify))
        row[delivery.revision.verify] = ({"verdict": reply.verdict, "details": reply.body,
                                          "at": reply.created_at.isoformat()} if reply else "asked, no answer yet")
    return list(out.values())
