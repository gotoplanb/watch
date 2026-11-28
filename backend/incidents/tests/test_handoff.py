"""Tier handoff briefs (ADR-040), hermetic: the deterministic stub, the escalate() hook (both
flag branches, auto vs manual actor phrasing), the soft-fail contract, provider dispatch, and
the newest-first detail rendering with the emphasized handoff card."""
import pytest
from django.contrib.auth.models import Group, User
from django.test import Client

from incidents import flags, handoff_ai, services
from incidents.tests.factories import make_incident
from incidents.models import Case, EventType, Tier
from incidents.rca_ai import DraftResult


@pytest.fixture(autouse=True)
def _handoff_on():
    flags.set_provider_for_tests(flags.InMemoryProvider({services.HANDOFF_FLAG: True}))
    yield
    flags.set_provider_for_tests(None)


def _mk_incident(**kw):
    return make_incident(source="test", title="checkout latency", dedupe_key="h1", **kw)


def _mk_user(name, tier):
    user = User.objects.create_user(name, password="pw")
    group, _ = Group.objects.get_or_create(name=tier)
    user.groups.add(group)
    return user


BASE_CTX = {
    "from_tier": "T2", "to_tier": "T3", "auto": True, "actor_label": "the SLA clock",
    "reason": "", "source": "check", "triage": "real (internal/software)",
    "open_for": "42 min", "event_count": 3,
}


# --- the stub brief ---

def test_stub_brief_covers_the_three_questions(settings):
    settings.HANDOFF_AI_PROVIDER = "stub"
    result = handoff_ai.brief(dict(BASE_CTX), "history")
    assert "WHAT HAS HAPPENED" in result.text
    assert "WHY T3 IS ENGAGED" in result.text
    assert "SLA clock expired" in result.text
    assert "WHAT T3 SHOULD DO NOW" in result.text
    assert "shop foreman" in result.text
    # T3 has no higher tier — the brief must never instruct an impossible escalation
    assert "escalate" not in result.text.split("WHAT T3 SHOULD DO NOW")[1].lower()
    assert "buck stops here" in result.text
    assert "real (internal/software)" in result.text
    assert result.provider == "stub"


def test_stub_brief_manual_escalation_names_the_human(settings):
    settings.HANDOFF_AI_PROVIDER = "stub"
    ctx = dict(BASE_CTX, auto=False, actor_label="t2a", reason="beyond my diagnosis",
               to_tier="T3")
    result = handoff_ai.brief(ctx, "history")
    assert "t2a deliberately escalated" in result.text
    assert "beyond my diagnosis" in result.text


@pytest.mark.parametrize("provider,module_name", [("bedrock", "bedrock"), ("conduct", "conduct")])
def test_brief_dispatches_to_model_providers(settings, monkeypatch, provider, module_name):
    settings.HANDOFF_AI_PROVIDER = provider
    import importlib
    module = importlib.import_module(f"incidents.{module_name}")
    seen = {}

    def fake_draft(prompt, source):
        seen["prompt"] = prompt
        seen["source"] = source
        return DraftResult(text="**WHAT HAS HAPPENED**\nBRIEF", provider=provider, model="m1")

    monkeypatch.setattr(module, "draft", fake_draft)
    result = handoff_ai.brief(dict(BASE_CTX), "THE HISTORY")
    # models reach for markdown even when told not to; the timeline is plain text
    assert result.text == "WHAT HAS HAPPENED\nBRIEF"
    assert result.model == "m1"
    assert "T3" in seen["prompt"]
    assert "shop foreman" in seen["prompt"]  # tier + role in prompt
    assert "THE HISTORY" in seen["source"]
    assert "SLA clock expired" in seen["source"]


def test_brief_unknown_provider_raises(settings):
    settings.HANDOFF_AI_PROVIDER = "gpt"
    with pytest.raises(handoff_ai.HandoffError, match="unknown HANDOFF_AI_PROVIDER"):
        handoff_ai.brief(dict(BASE_CTX), "h")


# --- the escalate() hook ---

@pytest.mark.django_db(transaction=True)
def test_escalate_posts_brief_as_newest_event(settings, django_capture_on_commit_callbacks):
    settings.HANDOFF_AI_PROVIDER = "stub"
    user = _mk_user("t2a", Tier.T2)
    incident = _mk_incident()
    with django_capture_on_commit_callbacks(execute=True):
        services.escalate(incident.id, actor=str(user.pk), reason="need the foreman")
    event = services.latest_handoff(incident)
    assert event.data["to_tier"] == "T2"
    assert "WHY T2 IS ENGAGED" in event.body
    assert "t2a deliberately escalated" in event.body
    assert event.actor == "system:handoff"


@pytest.mark.django_db(transaction=True)
def test_auto_escalation_brief_blames_the_clock(settings, django_capture_on_commit_callbacks):
    settings.HANDOFF_AI_PROVIDER = "stub"
    incident = _mk_incident()
    from incidents.models import Transition
    with django_capture_on_commit_callbacks(execute=True):
        services.escalate(incident.id, actor=Transition.SYSTEM_ACTOR)
    event = services.latest_handoff(incident)
    assert "SLA clock expired" in event.body


@pytest.mark.django_db(transaction=True)
def test_flag_off_no_brief(settings, django_capture_on_commit_callbacks):
    flags.set_provider_for_tests(flags.InMemoryProvider({services.HANDOFF_FLAG: False}))
    incident = _mk_incident()
    with django_capture_on_commit_callbacks(execute=True):
        services.escalate(incident.id, actor="1")
    assert services.latest_handoff(incident) is None


@pytest.mark.django_db(transaction=True)
def test_flag_unset_defaults_off(settings, django_capture_on_commit_callbacks):
    # watch#57: the Lambda now reads AppConfig, so an unset flag fails closed like any other.
    flags.set_provider_for_tests(flags.InMemoryProvider({}))
    incident = _mk_incident()
    with django_capture_on_commit_callbacks(execute=True):
        services.escalate(incident.id, actor="1")
    assert services.latest_handoff(incident) is None


@pytest.mark.django_db(transaction=True)
def test_brief_failure_never_breaks_escalation(settings, monkeypatch,
                                               django_capture_on_commit_callbacks):
    def boom(ctx, history):
        raise handoff_ai.HandoffError("model down")

    monkeypatch.setattr(handoff_ai, "brief", boom)
    incident = _mk_incident()
    with django_capture_on_commit_callbacks(execute=True):
        services.escalate(incident.id, actor="1")
    incident.refresh_from_db()
    assert incident.current_tier == Tier.T2          # escalation committed regardless
    # The card is reserved before the model is called (ADR-042), so a dead model leaves a card that
    # SAYS so rather than a silently missing brief — but never an exception into the escalation.
    assert services.latest_handoff(incident).data["status"] == "failed"


# --- the detail page: newest-first, handoff card on top ---

@pytest.mark.django_db(transaction=True)
def test_detail_renders_brief_first(settings, django_capture_on_commit_callbacks):
    settings.HANDOFF_AI_PROVIDER = "stub"
    user = _mk_user("t3a", Tier.T3)
    incident = _mk_incident()
    services.add_note(incident, actor="t1a", body="looked at the dashboards early on")
    with django_capture_on_commit_callbacks(execute=True):
        services.escalate(incident.id, actor=str(user.pk), reason="beyond T1")
    client = Client()
    client.force_login(user)
    html = client.get(f"/ui/incidents/{incident.id}/").content.decode()
    assert "Why you · handoff brief to T2" in html
    # newest-first: the brief appears before the earlier human note in the document
    assert html.index("Handoff brief") < html.index("looked at the dashboards early on")

# --- the human's stated reason (ADR-041) reaches the brief ---

@pytest.mark.django_db(transaction=True)
def test_ui_escalate_captures_optional_reason(settings, django_capture_on_commit_callbacks):
    """The escalation sheet's textarea is optional, but when filled it flows all the way into
    the next tier's handoff brief — the whole point of asking."""
    settings.HANDOFF_AI_PROVIDER = "stub"
    user = _mk_user("t2b", Tier.T2)
    incident = _mk_incident()
    client = Client()
    client.force_login(user)
    with django_capture_on_commit_callbacks(execute=True):
        client.post(f"/ui/assessments/{incident.id}/incident-action/",
                    {"action": "escalate", "expected_tier": incident.current_tier, "reason": "swapped the SDK back, no change — needs a vendor call"})
    transition = incident.transitions.get(to_tier=Tier.T2)
    assert transition.reason == "swapped the SDK back, no change — needs a vendor call"
    brief = services.latest_handoff(incident)
    assert "needs a vendor call" in brief.body      # quoted verbatim to the incoming responder
    assert "t2b deliberately escalated" in brief.body


@pytest.mark.django_db(transaction=True)
def test_ui_escalate_without_reason_still_escalates(settings, django_capture_on_commit_callbacks):
    """Optional means optional — an empty reason never blocks the escalation (ADR-041)."""
    settings.HANDOFF_AI_PROVIDER = "stub"
    user = _mk_user("t2c", Tier.T2)
    incident = _mk_incident()
    client = Client()
    client.force_login(user)
    with django_capture_on_commit_callbacks(execute=True):
        client.post(f"/ui/assessments/{incident.id}/incident-action/",
                    {"action": "escalate", "expected_tier": incident.current_tier, "reason": "   "})
    incident.refresh_from_db()
    assert incident.current_tier == Tier.T2
    assert services.latest_handoff(incident) is not None


# --- async generation: the card is reserved in the request, written off it (ADR-042) ---

@pytest.mark.django_db(transaction=True)
def test_escalate_enqueues_the_brief_when_a_worker_exists(settings, monkeypatch,
                                                          django_capture_on_commit_callbacks):
    """With a real queue the escalation must not pay the model's latency: it posts a PENDING card
    and hands the writing to the worker."""
    from incidents import queue
    settings.HANDOFF_AI_PROVIDER = "stub"
    calls = []
    queue.set_provider_for_tests(lambda kind, obj_id: calls.append((kind, obj_id)))
    monkeypatch.setattr(handoff_ai, "brief",
                        lambda *a: pytest.fail("the request thread must not call the model"))
    try:
        incident = _mk_incident()
        with django_capture_on_commit_callbacks(execute=True):
            services.escalate(incident.id, actor="1")
        event = services.latest_handoff(incident)
        assert event.data["status"] == "pending"
        assert event.body == ""
        assert calls == [("handoff", event.id)]
    finally:
        queue.set_provider_for_tests(None)


@pytest.mark.django_db(transaction=True)
def test_worker_fills_the_pending_card(settings, django_capture_on_commit_callbacks):
    from incidents import queue
    settings.HANDOFF_AI_PROVIDER = "stub"
    queue.set_provider_for_tests(lambda kind, obj_id: None)  # nothing drains it yet
    try:
        user = _mk_user("t2d", Tier.T2)
        incident = _mk_incident()
        with django_capture_on_commit_callbacks(execute=True):
            services.escalate(incident.id, actor=str(user.pk), reason="tried the runbook")
        event = services.latest_handoff(incident)
        queue.run_job("handoff", event.id)          # what run_sqs_worker does
    finally:
        queue.set_provider_for_tests(None)
    event = services.latest_handoff(incident)
    assert event.data["status"] == "ready"
    assert event.data["provider"] == "stub"
    assert "WHY T2 IS ENGAGED" in event.body
    assert "tried the runbook" in event.body


@pytest.mark.django_db(transaction=True)
def test_redelivered_job_never_overwrites_a_written_brief(settings,
                                                          django_capture_on_commit_callbacks):
    """At-least-once delivery: running the job twice must be a no-op the second time."""
    settings.HANDOFF_AI_PROVIDER = "stub"
    incident = _mk_incident()
    with django_capture_on_commit_callbacks(execute=True):
        services.escalate(incident.id, actor="1")      # local provider → written inline
    event = services.latest_handoff(incident)
    body, data = event.body, dict(event.data)
    pending = incident.history.get(kind="ai_event", data__kind="handoff")
    assert services.write_handoff_brief(pending.id) == event   # redelivery returns the written brief
    event = services.latest_handoff(incident)
    assert event.body == body
    assert event.data == data


@pytest.mark.django_db(transaction=True)
def test_a_failed_brief_marks_the_card_and_raises_for_redrive(settings, monkeypatch):
    """The card must not spin forever: a failure is visible, and the exception leaves the SQS
    message for redrive."""
    settings.HANDOFF_AI_PROVIDER = "stub"
    incident = _mk_incident()
    event = services.post_ai_event(incident, body="", actor="system:handoff",
                                   data={"kind": "handoff", "status": "pending", "to_tier": "T2",
                                         "ctx": dict(BASE_CTX)})

    def boom(ctx, history):
        raise handoff_ai.HandoffError("model down")

    monkeypatch.setattr(handoff_ai, "brief", boom)
    with pytest.raises(handoff_ai.HandoffError):
        services.write_handoff_brief(event.id)
    assert services.latest_handoff(incident).data["status"] == "failed"


@pytest.mark.django_db(transaction=True)
def test_detail_shows_the_pending_card_polling(settings, django_capture_on_commit_callbacks):
    from incidents import queue
    settings.HANDOFF_AI_PROVIDER = "stub"
    queue.set_provider_for_tests(lambda kind, obj_id: None)
    try:
        user = _mk_user("t2e", Tier.T2)
        incident = _mk_incident()
        with django_capture_on_commit_callbacks(execute=True):
            services.escalate(incident.id, actor=str(user.pk))
        client = Client()
        client.force_login(user)
        html = client.get(f"/ui/incidents/{incident.id}/").content.decode()
    finally:
        queue.set_provider_for_tests(None)
    assert "Writing the brief for T2" in html
    assert f"/ui/cases/{incident.id}/handoff/" in html
    assert "every 2s" in html


@pytest.mark.django_db
def test_handoff_partial_requires_login_and_stops_polling_once_written():
    incident = _mk_incident()
    client = Client()
    url = f"/ui/cases/{incident.id}/handoff/"
    assert client.get(url).status_code == 302  # login gate
    client.force_login(_mk_user("t1z", Tier.T1))
    assert client.get(url).content.decode().strip() == ""  # no brief started: nothing to show
    from incidents.assessments import append
    pending = append(incident, "ai_event", "brief", "system", {"kind": "handoff", "status": "pending", "to_tier": "T2"})
    assert "every 2s" in client.get(url).content.decode()
    append(incident, "handoff_ready", "Here is what happened.", "system",
           {"kind": "handoff", "status": "ready", "pending_id": pending.pk, "to_tier": "T2"})
    html = client.get(url).content.decode()
    assert "Here is what happened." in html
    assert "every 2s" not in html
    assert "<html" not in html  # the card, not the page


@pytest.mark.django_db
def test_ui_resolve_captures_what_fixed_it():
    user = _mk_user("t2f", Tier.T2)
    incident = _mk_incident()
    client = Client()
    client.force_login(user)
    client.post(f"/ui/assessments/{incident.id}/incident-action/",
                    {"action": "resolve", "expected_tier": incident.current_tier, "reason": "rolled back the payments deploy"})
    incident.refresh_from_db()
    transition = incident.transitions.latest("at")
    assert incident.engine_status == "RESOLVED"
    assert transition.reason == "rolled back the payments deploy"
    # and it reaches the RCA, which is the whole point of asking
    assert "rolled back the payments deploy" in services.rca_markdown(incident)


@pytest.mark.django_db
def test_ui_resolve_without_a_reason_still_resolves():
    user = _mk_user("t2g", Tier.T2)
    incident = _mk_incident()
    client = Client()
    client.force_login(user)
    client.post(f"/ui/assessments/{incident.id}/incident-action/",
                    {"action": "resolve", "expected_tier": incident.current_tier, "reason": "  "})
    incident.refresh_from_db()
    assert incident.engine_status == "RESOLVED"
    assert incident.transitions.latest("at").reason == "resolved"  # the default, not blank


def test_send_outcome_carries_reason_to_the_engine(settings, monkeypatch):
    """Cloud path: the commit Lambda already reads `reason` — send_outcome must ship it (ADR-041)."""
    settings.ESCALATION_LOCAL_MODE = False
    from incidents import escalation
    sent = {}

    class FakeClient:
        class exceptions:
            class TaskDoesNotExist(Exception):
                pass

        def send_task_success(self, taskToken, output):
            sent["output"] = output

    monkeypatch.setattr(escalation, "_client", lambda: FakeClient())
    incident = Case(current_task_token="tok")
    escalation.send_outcome(incident, escalation.OUTCOME_ESCALATE, actor="7",
                            reason="exhausted my runbooks")
    assert '"reason": "exhausted my runbooks"' in sent["output"]
    assert '"actor": "7"' in sent["output"]

