"""The email seam (ADR-051 §5), beside the ntfy/IRM paging seam (ADR-013/066).

`WATCH_DELIVERY_MODE` picks the transport:
- `local` (default): the local outbox only. Nothing leaves the machine; the receipt is the record.
- `django`: Django's email backend as well. Locally that's the console backend (the message
  prints in the server log); in the cloud, an SES backend (ADR-058) once a sender is verified.

Callers never talk to a transport directly, so moving to SES is configuration, not code."""
from django.conf import settings
from django.core.mail import send_mail

TRANSPORTS = ("local", "django")


def transport() -> str:
    mode = settings.WATCH_DELIVERY_MODE
    if mode not in TRANSPORTS:
        raise ValueError(f"No email transport {mode!r} (expected local or django).")
    return mode


def send(recipients, subject: str, body: str) -> str:
    """Deliver one message; returns the transport used. `local` delivers nothing itself: the caller's
    receipt row (the outbox) is the delivery."""
    mode = transport()
    if mode == "django" and recipients:
        send_mail(subject, body, f"watch@{settings.WATCH_EMAIL_DOMAIN}", list(recipients), fail_silently=False)
    return mode
