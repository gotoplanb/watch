"""Hooks on case life-cycle events (ADR-073). A hook is a signed webhook (ADR-023's HMAC format)
that reacts to events; it never gates or changes the case. It filters on the event type and the
case's fields. Delivery is at least once: a failed delivery is retried with backoff and every
attempt is in the delivery log. Admins manage hooks on the page, the API, MCP and `wt hooks`."""
from datetime import timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.utils import timezone

from .models import DeliveryStatus, WebhookDelivery, WebhookSubscription

# The catalog: every event a hook can subscribe to. Case events carry the case's snapshot.
EVENTS = {
    "case.opened": "A case was opened (a signal, an email, a person or a direct-intake incident).",
    "case.concluded": "An assessment recorded its conclusion (verdict and confidence).",
    "case.triaged": "The triage assistant classified the case.",
    "case.promoted": "An assessment became an incident.",
    "case.acknowledged": "Someone acknowledged the incident at its tier.",
    "case.escalated": "The incident moved up a tier (a person, the clock or unanswered nudges).",
    "case.resolved": "The incident was resolved.",
    "case.review": "The case moved to review (the RCA).",
    "case.closed": "The case closed (no issue, resolved without review, or the RCA finalized).",
    "case.update_sent": "A stakeholder update was sent.",
    "mode.race.opened": "Race mode started.",
    "mode.race.closed": "Race mode ended (the all-clear).",
    "mode.race.suggested": "Triage suggested race mode.",
    "check.completed": "A session check finished.",
}
FILTER_FIELDS = ("source", "service", "customer", "severity", "tier", "stage")
MAX_ATTEMPTS = 5


def _require_admin(user):
    if not (user and (user.is_staff or user.is_superuser)):
        raise PermissionError("Only an admin can manage hooks.")


def _clean_filters(filters) -> dict:
    if not filters:
        return {}
    if not isinstance(filters, dict):
        raise ValueError("Filters are a map of case field to allowed values.")
    clean = {}
    for field, values in filters.items():
        if field not in FILTER_FIELDS:
            raise ValueError(f"Filter on {', '.join(FILTER_FIELDS)}; not {field!r}.")
        values = [values] if isinstance(values, str) else list(values or [])
        values = [str(v).strip() for v in values if str(v).strip()]
        if values:
            clean[field] = values
    return clean


def create(user, *, url: str, secret: str, events=None, filters=None, description: str = "") -> WebhookSubscription:
    _require_admin(user)
    url = (url or "").strip()
    if urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc:
        raise ValueError("Give the receiver's http(s) URL.")
    if len((secret or "").strip()) < 16:
        raise ValueError("Give a signing secret of at least 16 characters; the receiver checks the signature with it.")
    events = [e.strip() for e in (events or []) if e and e.strip()]
    unknown = [e for e in events if e not in EVENTS]
    if unknown:
        raise ValueError(f"Unknown event(s): {', '.join(unknown)}. See the catalog.")
    return WebhookSubscription.objects.create(url=url, secret=secret.strip(), event_types=events,
                                              filters=_clean_filters(filters), description=(description or "").strip()[:256])


def remove(user, hook_id) -> bool:
    _require_admin(user)
    return WebhookSubscription.objects.filter(pk=hook_id).update(active=False) > 0


def as_dict(hook: WebhookSubscription, deliveries: int = 0) -> dict:
    """A hook as the API, MCP and wt show it. The secret is never shown."""
    return {"id": str(hook.id), "url": hook.url, "events": hook.event_types or ["(all)"], "filters": hook.filters,
            "description": hook.description, "active": hook.active, "created_at": hook.created_at.isoformat(),
            "recent_deliveries": [{"event": d.event_type, "status": d.status, "status_code": d.status_code,
                                   "attempts": d.attempts, "at": d.updated_at.isoformat()}
                                  for d in hook.deliveries.order_by("-updated_at")[:deliveries]]}


def retry_due(now=None) -> int:
    """Re-POST failed deliveries with exponential backoff (1, 2, 4, 8 minutes), up to MAX_ATTEMPTS.
    Local mode only: in the cloud the queue worker's redrive does this (ADR-025)."""
    from . import events
    if not settings.WEBHOOKS_LOCAL_MODE:
        return 0
    now = now or timezone.now()
    retried = 0
    for delivery in WebhookDelivery.objects.filter(status=DeliveryStatus.FAILED, attempts__lt=MAX_ATTEMPTS,
                                                   subscription__active=True).select_related("subscription")[:50]:
        if now - delivery.updated_at < timedelta(minutes=2 ** (delivery.attempts - 1)):
            continue
        events.redeliver(delivery)
        retried += 1
    return retried
