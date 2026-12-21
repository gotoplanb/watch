"""Versioned review windows and delivery through the email seam (ADR-051 §5: the local outbox by
default, Django's email backend when configured)."""
from datetime import timedelta
from email.message import EmailMessage

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import events, feed, flags, notify_email, timers
from .assessments import AssessmentConflict, append
from .models import Case, Communication, CommunicationRevision, OutboxMessage

AUTOSEND_FLAG = "update_email_autosend"  # ADR-051 §4: the one kill switch for every auto-send
ASSISTANT = "system:t1-assistant"         # who drafts the cadence updates (ADR-051 §3)
AI_FOOTER = "\n\n-- \nThis update was drafted by Watch's AI assistant and sent automatically."


def validate_recipients(recipients):
    if isinstance(recipients, str):
        recipients = recipients.replace(";", ",").split(",")
    if not isinstance(recipients, list) or not 1 <= len(recipients) <= 30:
        raise ValueError("Provide between 1 and 30 recipients: email addresses or feed:<name> status feeds.")
    cleaned = []
    for address in recipients:
        if not isinstance(address, str):
            raise ValueError("Each recipient must be an email address.")
        if feed.is_feed(address):  # a customer's status feed (ADR-078)
            address = feed.normalize(address)
            if address not in cleaned:
                cleaned.append(address)
            continue
        try:
            validate_email(address.strip())
        except ValidationError as exc:
            raise ValueError("Each recipient must be a valid email address.") from exc
        if address.strip().lower() not in cleaned:
            cleaned.append(address.strip().lower())
    return cleaned


def _lock(pk):
    identity = Communication.objects.only("case_id").get(pk=pk)
    assessment = Case.objects.select_for_update().get(pk=identity.case_id)
    communication = Communication.objects.select_for_update().get(pk=pk)
    return assessment, communication


def _version(communication, expected):
    if communication.revision != expected:
        raise AssessmentConflict("This draft changed. Refresh before acting on it.")


VERIFY = {"", "impact", "recovery"}


def _verify(verify, recipients) -> str:
    """A verification request (ADR-079) needs a feed to ask; returns the checked value."""
    verify = (verify or "").strip().lower()
    if verify not in VERIFY:
        raise ValueError("verify must be impact, recovery, or empty.")
    if verify and not feed.split(recipients)[1]:
        raise ValueError("A verification request asks a customer's feed: add a feed:<name> recipient.")
    return verify


def _content(subject, body, recipients):
    if not subject.strip() or len(subject) > 512 or "\n" in subject or "\r" in subject:
        raise ValueError("Provide a single-line subject of at most 512 characters.")
    if not body.strip() or len(body) > 50000:
        raise ValueError("Provide a message of at most 50,000 characters.")
    return subject.strip(), body.strip(), validate_recipients(recipients)


@transaction.atomic
def draft(pk, *, actor, subject, body, recipients, review_seconds=None, sla_seconds=None,
          auto_send=False, purpose="update", sla_deadline=None, verify=""):
    assessment = Case.objects.select_for_update().get(pk=pk)
    # Unset windows come from the timer catalog, for the case's policy and the current mode (#77).
    if review_seconds is None:
        review_seconds = timers.seconds("review_window", policy=assessment.automation_policy)
    if sla_seconds is None:
        sla_seconds = timers.seconds("communication_sla", policy=assessment.automation_policy)
    subject, body, recipients = _content(subject, body, recipients)
    feed.check_scope(assessment, recipients)
    verify = _verify(verify, recipients)
    if not 1 <= review_seconds <= 86400 or not 1 <= sla_seconds <= 604800:
        raise ValueError("Choose a positive review window and SLA within the supported range.")
    if purpose not in {"initial", "update"}:
        raise ValueError("Choose initial response or status update.")
    now = timezone.now()
    # Initial response starts at signal receipt; later updates start at drafting.
    deadline = sla_deadline or ((assessment.created_at if purpose == "initial" else now) + timedelta(seconds=sla_seconds))
    row = Communication.objects.create(
        case=assessment, purpose=purpose, auto_send=auto_send,
        review_deadline=min(now + timedelta(seconds=review_seconds), deadline), sla_deadline=deadline,
    )
    CommunicationRevision.objects.create(communication=row, version=1, subject=subject, body=body,
                                          recipients=recipients, actor=actor, auto_send_approved=auto_send,
                                          verify=verify)
    append(assessment, "communication_drafted", f"Drafted: {subject}", actor,
           {"communication_id": str(row.pk), "revision": 1, "recipients": recipients,
            "auto_send_approved": auto_send, "verify": verify})
    append(assessment, "review_window_started", "Human communication review window started.", actor,
           {"communication_id": str(row.pk), "review_deadline": row.review_deadline.isoformat(),
            "sla_deadline": deadline.isoformat()})
    return row


@transaction.atomic
def edit(pk, *, actor, expected_version, subject, body, recipients, auto_send, verify=None):
    """A new revision. `verify=None` keeps the current revision's request."""
    assessment, row = _lock(pk)
    _version(row, expected_version)
    if row.state != "review" or timezone.now() >= row.review_deadline:
        raise AssessmentConflict("The review window has closed. This draft can no longer be edited.")
    subject, body, recipients = _content(subject, body, recipients)
    feed.check_scope(assessment, recipients)
    verify = _verify(row.current.verify if verify is None else verify, recipients)
    row.revision += 1
    row.auto_send = auto_send
    CommunicationRevision.objects.create(communication=row, version=row.revision, subject=subject,
                                          body=body, recipients=recipients, actor=actor,
                                          auto_send_approved=auto_send, verify=verify)
    row.save(update_fields=["revision", "auto_send"])
    append(assessment, "communication_edited", f"Draft revision {row.revision} saved; deadline unchanged.", actor,
           {"communication_id": str(row.pk), "revision": row.revision, "auto_send_approved": auto_send})
    return row


@transaction.atomic
def suppress(pk, *, actor, expected_version, reason):
    assessment, row = _lock(pk)
    _version(row, expected_version)
    if not reason.strip():
        raise ValueError("A suppression reason is required.")
    if row.state == "suppressed":
        return row
    if row.state != "review" or timezone.now() >= row.review_deadline:
        raise AssessmentConflict("This communication has already been sent or its review window has closed.")
    row.state, row.suppression_reason = "suppressed", reason.strip()
    row.save(update_fields=["state", "suppression_reason"])
    append(assessment, "communication_suppressed", reason.strip(), actor,
           {"communication_id": str(row.pk), "revision": row.revision})
    return row


def _lapse_unless_authorized(assessment, row, revision) -> bool:
    """The review window ran out untouched: True if the draft may send itself, else it lapses.
    ADR-051 §4: per-message opt-in, and one kill switch for all auto-send (default off)."""
    append(assessment, "review_window_expired", "Communication review window expired without intervention.",
           data={"communication_id": str(row.pk), "revision": row.revision})
    if row.auto_send and revision.auto_send_approved and flags.is_enabled(AUTOSEND_FLAG, default=False):
        return True
    row.state = "expired"
    row.save(update_fields=["state"])
    append(assessment, "communication_expired", "Automatic delivery is not authorized; manual action required.",
           data={"communication_id": str(row.pk)})
    if revision.actor == ASSISTANT:  # an AI draft nobody touched counts as an unanswered nudge
        Case.objects.filter(pk=assessment.pk).update(unanswered_nudges=F("unanswered_nudges") + 1)
    return False


def _deliver(assessment, row, revision, *, actor, automatic):
    """Send through the email seam, keep the receipt, record it, and announce `case.update_sent`."""
    via = notify_email.transport()
    now = timezone.now()
    ai_drafted = revision.actor == ASSISTANT
    emails, _ = feed.split(revision.recipients)
    notify_email.send(emails, revision.subject, revision.body + (AI_FOOTER if automatic and ai_drafted else ""))
    feeds = feed.deliver(assessment, row, revision, now)
    OutboxMessage.objects.get_or_create(communication=row, defaults={"revision": revision, "delivered_at": now,
                                                                      "transport": via})
    row.state, row.sent_at, row.sent_by, row.is_automatic = "sent", now, actor, automatic
    row.save(update_fields=["state", "sent_at", "sent_by", "is_automatic"])
    label = "AI-drafted, auto-sent" if automatic and ai_drafted else "Delivered"
    places = [f"feed:{slug}" for slug in feeds]
    if emails or not places:
        places.insert(0, "the local outbox" if via == "local" else "email")
    where = " and ".join(places)
    append(assessment, "communication_auto_sent" if automatic else "communication_sent",
           f"{label} to {where}: {revision.subject}", actor,
           {"communication_id": str(row.pk), "revision": revision.version, "transport": via,
            "ai_drafted": ai_drafted, "feeds": feeds, "sla_met": row.sla_met, "sla_deadline": row.sla_deadline.isoformat(),
            "sent_at": now.isoformat()})
    transaction.on_commit(lambda: events.emit("case.update_sent", {
        "case": assessment.number, "communication_id": str(row.pk), "subject": revision.subject,
        "recipients": revision.recipients, "automatic": automatic, "ai_drafted": ai_drafted, "transport": via}))
    return row


@transaction.atomic
def send(pk, *, actor, expected_version=None, automatic=False):
    assessment, row = _lock(pk)
    if expected_version is not None:
        _version(row, expected_version)
    if row.state == "sent":
        return row
    if row.state not in {"review", "expired"}:
        raise AssessmentConflict("Suppressed communications cannot be sent.")
    revision = row.current
    if automatic:
        if row.state != "review" or timezone.now() < row.review_deadline:
            return row
        if not _lapse_unless_authorized(assessment, row, revision):
            return row
    return _deliver(assessment, row, revision, actor=actor, automatic=automatic)


def draft_text(assessment):
    scope = f"{assessment.customer or 'the affected customer'} / {assessment.service or 'the reported service'}"
    if assessment.verdict == "no_issue":
        lead = f"We have assessed the reported concern for {scope}. The configured checks found no evidence of degradation."
    elif assessment.verdict == "degraded":
        lead = f"We have confirmed {assessment.get_impact_display().lower()} customer impact for {scope}."
    else:
        lead = f"We are assessing the reported concern for {scope}. Customer impact remains inconclusive."
    supplier = f"\nSupplier context: {assessment.supplier}. Supplier status is being assessed against customer-specific evidence." if assessment.supplier else ""
    return f"Update: {assessment.title}", f"{lead}{supplier}\n\n{assessment.conclusion}\n\nWe will provide another update when there is a material change.\n\nWATCH Operations"


def message_bytes(receipt):
    revision = receipt.revision
    message = EmailMessage()
    message["Subject"] = revision.subject
    message["To"] = ", ".join(revision.recipients)
    message["From"] = f"watch@{settings.WATCH_EMAIL_DOMAIN}"
    message["Message-ID"] = f"<{receipt.pk}@{settings.WATCH_EMAIL_DOMAIN}>"
    message["X-Watch-Delivery"] = "local-outbox"
    footer = AI_FOOTER if receipt.communication.is_automatic and revision.actor == ASSISTANT else ""
    message.set_content(revision.body + footer + "\n\nLocal delivery preview. No external email was transmitted.")
    return message.as_bytes()
