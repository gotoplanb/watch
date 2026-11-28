"""Per-tier assistant cadence (ADR-051): T1 nudges that escalate when nobody answers, drafted
stakeholder updates, the T2 digest, the email seam, and every cadence behind its own flag."""
from datetime import timedelta

import pytest
from django.contrib.auth.models import Group, User
from django.core import mail
from django.utils import timezone

from incidents import assistant, cadence, communications, flags, modes, notify_email, services
from incidents.models import AssessmentPolicy, CaseEvent, OnCallShift, TierDigest
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db
ALL_ON = {assistant.NUDGE_FLAG: True, assistant.DRAFTS_FLAG: True, assistant.DIGEST_FLAG: True,
          communications.AUTOSEND_FLAG: True}


@pytest.fixture(autouse=True)
def local(settings):
    settings.ESCALATION_LOCAL_MODE = True
    settings.NUDGE_ESCALATE_AFTER = 2
    settings.NUDGE_AI_PROVIDER = "stub"
    flags.set_provider_for_tests(flags.InMemoryProvider(ALL_ON))
    yield
    flags.set_provider_for_tests(None)


def _later(minutes):
    return timezone.now() + timedelta(minutes=minutes)


def test_nudges_post_reset_on_human_activity_and_escalate_when_unanswered():
    case = make_incident(title="Checkout errors")
    assert assistant.nudge(case.pk, timezone.now()) is None  # starts the clock
    case.refresh_from_db()
    assert case.next_nudge_at
    assert assistant.nudge(case.pk, timezone.now()) is None  # not due yet
    assert assistant.nudge(case.pk, _later(6)) == "nudged"
    nudge = case.history.get(kind="ai_event", data__kind="nudge")
    assert nudge.actor == assistant.ASSISTANT
    assert "Next: Acknowledge the incident." in nudge.body
    CaseEvent.objects.create(case=case, kind="comment", body="checked the dashboards", actor="t1a",
                             occurred_at=_later(7))  # a person answered the nudge
    assert assistant.nudge(case.pk, _later(12)) == "nudged"
    case.refresh_from_db()
    assert case.unanswered_nudges == 0
    assert assistant.nudge(case.pk, _later(18)) == "nudged"  # nobody answered the last one
    case.refresh_from_db()
    assert case.unanswered_nudges == 1
    assert assistant.nudge(case.pk, _later(24)) == "escalated"
    case.refresh_from_db()
    assert case.current_tier == "T2"
    assert case.transitions.get(to_tier="T2").actor == assistant.ESCALATION_ACTOR
    assert assistant.nudge(case.pk, _later(30)) is None  # T2 isn't nudged
    case.refresh_from_db()
    assert case.next_nudge_at is None


def test_a_refused_nudge_escalation_is_logged_not_raised(monkeypatch):
    case = make_incident()
    type(case).objects.filter(pk=case.pk).update(next_nudge_at=timezone.now(), last_nudge_at=timezone.now(),
                                                  unanswered_nudges=5)

    def refuse(*a, **k):
        raise services.ActionError("moved", 409)
    monkeypatch.setattr(services, "act", refuse)
    assert assistant.nudge(case.pk, _later(1)) is None


def test_nudge_text_falls_back_to_the_stub_when_the_model_fails(settings, monkeypatch):
    settings.NUDGE_AI_PROVIDER = "conduct"
    from incidents import conduct
    monkeypatch.setattr(conduct, "draft", lambda *a: (_ for _ in ()).throw(RuntimeError("down")))
    case = make_incident(acknowledged_at=timezone.now())
    text, provider = assistant._nudge_text(case, None)
    assert provider == "stub"
    assert "escalate if this needs T2" in text

    class Result:
        text = " Nothing new. Next: check the deploy log. "
    monkeypatch.setattr(conduct, "draft", lambda *a: Result())
    assert assistant._nudge_text(case, None) == ("Nothing new. Next: check the deploy log.", "conduct")


def _policy(**kw):
    return AssessmentPolicy.objects.create(name="Checkout", active=True, recipients=["ops@example.test"], **kw)


def test_update_drafts_on_cadence_to_the_policy_recipients():
    case = make_incident(automation_policy=_policy(auto_send=False))
    assert assistant.draft_update(case.pk, timezone.now()) is None  # starts the clock
    draft = assistant.draft_update(case.pk, _later(31))
    assert draft.current.actor == assistant.ASSISTANT
    assert draft.current.recipients == ["ops@example.test"]
    assert draft.auto_send is False
    assert assistant.draft_update(case.pk, _later(62)) is None  # one draft waits for review at a time
    bare = make_incident()
    assistant.draft_update(bare.pk, timezone.now())
    assert assistant.draft_update(bare.pk, _later(31)) is None  # nobody to tell
    assert assistant.draft_update(bare.pk, _later(32)) is None  # not due again yet


def test_an_untouched_ai_draft_lapses_as_an_unanswered_nudge():
    case = make_incident(automation_policy=_policy(auto_send=False))
    assistant.draft_update(case.pk, timezone.now())
    draft = assistant.draft_update(case.pk, _later(31))
    type(draft).objects.filter(pk=draft.pk).update(review_deadline=timezone.now() - timedelta(seconds=1))
    assert communications.send(draft.pk, actor="system:deadline", automatic=True).state == "expired"
    case.refresh_from_db()
    assert case.unanswered_nudges == 1


def test_an_authorized_ai_draft_is_auto_sent_labeled_and_announced(django_capture_on_commit_callbacks, monkeypatch):
    sent = []
    monkeypatch.setattr("incidents.events.emit", lambda kind, data: sent.append((kind, data)))
    case = make_incident(automation_policy=_policy(auto_send=True))
    assistant.draft_update(case.pk, timezone.now())
    draft = assistant.draft_update(case.pk, _later(31))
    type(draft).objects.filter(pk=draft.pk).update(review_deadline=timezone.now() - timedelta(seconds=1))
    with django_capture_on_commit_callbacks(execute=True):
        communications.send(draft.pk, actor="system:deadline", automatic=True)
    draft.refresh_from_db()
    assert draft.state == "sent"
    event = case.history.get(kind="communication_auto_sent")
    assert event.body.startswith("AI-drafted, auto-sent to the local outbox")
    assert "drafted by Watch's AI assistant" in communications.message_bytes(draft.receipt).decode()
    assert sent[0][0] == "case.update_sent"
    assert sent[0][1]["ai_drafted"] is True


def test_the_kill_switch_stops_every_auto_send():
    flags.set_provider_for_tests(flags.InMemoryProvider({communications.AUTOSEND_FLAG: False}))
    case = make_incident(automation_policy=_policy(auto_send=True))
    draft = communications.draft(case.pk, actor="t2a", subject="Update", body="Body",
                                 recipients=["ops@example.test"], auto_send=True)
    type(draft).objects.filter(pk=draft.pk).update(review_deadline=timezone.now() - timedelta(seconds=1))
    assert communications.send(draft.pk, actor="system:deadline", automatic=True).state == "expired"
    case.refresh_from_db()
    assert case.unanswered_nudges == 0  # a person's draft lapsing isn't a missed nudge


def test_django_transport_sends_real_email(settings):
    settings.WATCH_DELIVERY_MODE = "django"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    case = make_incident()
    draft = communications.draft(case.pk, actor="t2a", subject="Update", body="Body", recipients=["ops@example.test"])
    communications.send(draft.pk, actor="t2a")
    assert mail.outbox[0].subject == "Update"
    draft.refresh_from_db()
    assert draft.receipt.transport == "django"
    assert notify_email.send([], "x", "y") == "django"  # nobody to send to: nothing sent
    settings.WATCH_DELIVERY_MODE = "pigeon"
    with pytest.raises(ValueError, match="No email transport"):
        notify_email.transport()


def _t2_on_call(email="t2@example.test"):
    user = User.objects.create_user("t2oncall", email=email)
    user.groups.add(Group.objects.get_or_create(name="T2")[0])
    now = timezone.now()
    OnCallShift.objects.create(tier="T2", user=user, starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=8))
    return user


def test_t2_digest_lists_what_moved_and_what_stalled(settings):
    settings.WATCH_DELIVERY_MODE = "django"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    now = timezone.now() + timedelta(hours=2)  # everything created "now" is two hours old by then
    assert assistant.t2_digest(now) is None  # nothing open at T2: no digest
    moving = make_incident(title="Payments slow", current_tier="T2")
    quiet = make_incident(title="Search stale", current_tier="T2")
    CaseEvent.objects.create(case=moving, kind="comment", body="rolled back", actor="t2a",
                             occurred_at=now - timedelta(minutes=10))
    user = _t2_on_call()
    digest = assistant.t2_digest(now)
    assert digest.recipient == user
    assert f"Moved in the last hour:\n- {moving.number} Payments slow" in digest.body
    assert f"Stalled (nothing in the last hour):\n- {quiet.number} Search stale" in digest.body
    assert digest.transport == "django"
    assert mail.outbox[0].to == ["t2@example.test"]
    assert assistant.t2_digest(now + timedelta(minutes=5)) is None  # one an hour
    assert TierDigest.objects.count() == 1


def test_no_digest_in_race_mode():
    make_incident(current_tier="T2")
    t2 = User.objects.create_user("lead")
    t2.groups.add(Group.objects.get_or_create(name="T2")[0])
    modes.switch(t2, "race", "release")
    assert assistant.t2_digest(timezone.now()) is None


def test_digest_email_failure_still_keeps_the_digest(settings, monkeypatch):
    make_incident(current_tier="T2")
    _t2_on_call()
    monkeypatch.setattr(notify_email, "send", lambda *a: (_ for _ in ()).throw(RuntimeError("smtp down")))
    digest = assistant.t2_digest(timezone.now())
    assert digest.transport == ""


def test_the_sweep_runs_each_cadence_only_behind_its_flag(django_capture_on_commit_callbacks):
    case = make_incident(automation_policy=_policy(auto_send=False))
    make_incident(current_tier="T2")
    type(case).objects.filter(pk=case.pk).update(next_nudge_at=timezone.now() - timedelta(seconds=1),
                                                  next_update_draft_at=timezone.now() - timedelta(seconds=1))
    with django_capture_on_commit_callbacks(execute=True):
        counts = cadence.tick()
    assert counts["nudges"] == 1
    assert counts["update_drafts"] == 1
    assert counts["digests"] == 1
    flags.set_provider_for_tests(flags.InMemoryProvider({}))  # every cadence defaults off
    other = make_incident()
    type(other).objects.filter(pk=other.pk).update(next_nudge_at=timezone.now() - timedelta(seconds=1))
    counts = cadence.tick()
    assert counts["nudges"] == counts["update_drafts"] == counts["digests"] == 0


def test_digest_failure_is_counted_not_raised(monkeypatch):
    monkeypatch.setattr(assistant, "t2_digest", lambda now: (_ for _ in ()).throw(RuntimeError("boom")))
    counts = {"errors": 0, "nudges": 0, "update_drafts": 0, "digests": 0}
    assistant.run(timezone.now(), counts)
    assert counts["errors"] == 1


def test_the_digest_shows_on_the_list_the_api_and_mcp():
    from django.test import Client
    from rest_framework.test import APIClient

    from incidents import mcp_server
    viewer = User.objects.create_user("viewer")
    api = APIClient()
    api.force_authenticate(viewer)
    assert api.get("/api/digest/").json() == {"digest": None}
    mcp_server._principal.set(viewer.pk)
    assert mcp_server.get_t2_digest() == {"digest": None}
    make_incident(title="Payments slow", current_tier="T2")
    assistant.t2_digest(timezone.now())
    assert api.get("/api/digest/").json()["digest"]["body"].startswith("1 open T2 incident.")
    assert mcp_server.get_t2_digest()["digest"]["recipient"] is None
    page = Client()
    page.force_login(viewer)
    assert "T2 digest" in page.get("/ui/incidents/").content.decode()
