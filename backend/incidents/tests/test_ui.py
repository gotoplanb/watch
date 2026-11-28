"""Unit tests for the server-rendered incident UI (ADR-011/021): rendering, HTMX partials,
auth/authz, timeline notes + annotations + RCA — hermetic via the Django test client in LOCAL_MODE."""
import pytest
from django.contrib.auth.models import Group, User
from django.test import Client

from incidents import services
from incidents.tests.factories import incidents, make_incident
from incidents.models import Annotation, AnnotationTag, Status, TimelineEvent, Tier


@pytest.fixture
def client():
    return Client()


def _user(username, *tiers):
    user = User.objects.create(username=username)
    for tier in tiers:
        user.groups.add(Group.objects.get_or_create(name=tier)[0])
    return user


def _incident(tier=Tier.T1, **kw):
    data = dict(source="sumo", payload={}, title="disk full",
                dedupe_key=f"ui-{tier}-{incidents().count()}", current_tier=tier)
    data.update(kw)
    return make_incident(**data)


@pytest.mark.django_db
def test_list_redirects_anonymous_to_login(client):
    resp = client.get("/ui/incidents/")
    assert resp.status_code == 302
    assert "/api-auth/login/" in resp["Location"]


@pytest.mark.django_db
def test_settings_requires_login(client):
    resp = client.get("/ui/settings/")
    assert resp.status_code == 302
    assert "/api-auth/login/" in resp["Location"]


@pytest.mark.django_db
def test_settings_shows_own_api_key(client, settings):
    from incidents import apikeys
    settings.API_KEY_SECRET = "unit-key-secret"
    user = _user("keyholder")
    client.force_login(user)
    body = client.get("/ui/settings/").content.decode()
    assert apikeys.api_key_for(user) in body
    assert "Authorization: Bearer" in body
    # both ingest examples, with the digest's distinct content-field body
    assert "/&lt;env&gt;/status" in body
    assert "/&lt;env&gt;/digest" in body
    assert '"content":' in body


@pytest.mark.django_db
def test_rotate_keys_rolls_the_shown_key(client, settings):
    from incidents import apikeys
    settings.API_KEY_SECRET = "unit-key-secret"
    user = _user("rotator")
    client.force_login(user)
    before = apikeys.api_key_for(user)
    assert client.post("/ui/settings/rotate-keys/").status_code == 302  # back to settings
    after = apikeys.api_key_for(user)
    assert after != before
    body = client.get("/ui/settings/").content.decode()
    assert after in body
    assert before not in body


@pytest.mark.django_db
def test_rotate_keys_requires_login(client):
    resp = client.post("/ui/settings/rotate-keys/")
    assert resp.status_code == 302
    assert "/api-auth/login/" in resp["Location"]


@pytest.mark.django_db
def test_change_password_requires_login(client):
    resp = client.post("/ui/settings/change-password/")
    assert resp.status_code == 302
    assert "/api-auth/login/" in resp["Location"]


@pytest.mark.django_db
def test_change_password_success_keeps_session(client):
    user = _user("changer")
    user.set_password("oldpassword123")
    user.save()
    client.force_login(user)
    resp = client.post("/ui/settings/change-password/", {
        "old_password": "oldpassword123",
        "new_password1": "rotated-password",
        "new_password2": "rotated-password",
    })
    assert resp.status_code == 302
    assert resp["Location"] == "/ui/settings/"
    user.refresh_from_db()
    assert user.check_password("rotated-password")
    # update_session_auth_hash keeps THIS session valid — still authed on the next request
    assert client.get("/ui/settings/").status_code == 200


@pytest.mark.django_db
def test_change_password_wrong_old_is_rejected(client):
    user = _user("wrongold")
    user.set_password("oldpassword123")
    user.save()
    client.force_login(user)
    resp = client.post("/ui/settings/change-password/", {
        "old_password": "not-the-old-one",
        "new_password1": "rotated-password",
        "new_password2": "rotated-password",
    })
    assert resp.status_code == 302
    user.refresh_from_db()
    assert user.check_password("oldpassword123")  # unchanged
    body = client.get("/ui/settings/").content.decode()
    assert "Could not change password" in body


@pytest.mark.django_db
def test_change_password_weak_is_rejected(client):
    user = _user("weakling")
    user.set_password("oldpassword123")
    user.save()
    client.force_login(user)
    # "password" clears the length floor but the CommonPasswordValidator rejects it
    client.post("/ui/settings/change-password/", {
        "old_password": "oldpassword123",
        "new_password1": "password",
        "new_password2": "password",
    })
    user.refresh_from_db()
    assert user.check_password("oldpassword123")  # unchanged
    assert "Could not change password" in client.get("/ui/settings/").content.decode()


@pytest.mark.django_db
def test_change_password_mismatch_is_rejected(client):
    user = _user("mismatch")
    user.set_password("oldpassword123")
    user.save()
    client.force_login(user)
    client.post("/ui/settings/change-password/", {
        "old_password": "oldpassword123",
        "new_password1": "rotated-password",
        "new_password2": "different-typo-pw",
    })
    user.refresh_from_db()
    assert user.check_password("oldpassword123")  # unchanged


@pytest.mark.django_db
def test_settings_shows_own_paging_topic(client, settings):
    settings.PAGING_ENV = "test"
    settings.NTFY_TOPIC_SECRET = "s3kret"
    user = _user("t2a", "T2")
    client.force_login(user)
    resp = client.get("/ui/settings/")
    assert resp.status_code == 200
    body = resp.content.decode()
    from incidents import apikeys
    own = services.paging_topic("user", user.id, seed=apikeys.seed_for(user))
    assert own in body
    assert own.startswith(f"watch-test-user-{user.id}-")
    # tier fallback topic for the user's tier is shown; the raw secret never is
    assert services.paging_topic("tier", "T2") in body
    assert "s3kret" not in body


@pytest.mark.django_db
def test_settings_does_not_leak_other_users_topics(client, settings):
    settings.NTFY_TOPIC_SECRET = "s3kret"
    other = _user("t3a", "T3")
    me = _user("t1a", "T1")
    client.force_login(me)
    body = client.get("/ui/settings/").content.decode()
    from incidents import apikeys
    assert services.paging_topic("user", me.id, seed=apikeys.seed_for(me)) in body
    assert services.paging_topic("user", other.id, seed=apikeys.seed_for(other)) not in body
    assert services.paging_topic("tier", "T3") not in body  # not my tier


@pytest.mark.django_db
def test_settings_warns_when_secret_unset(client, settings):
    settings.NTFY_TOPIC_SECRET = ""
    client.force_login(_user("plain"))
    body = client.get("/ui/settings/").content.decode()
    assert "not salted" in body.lower()


@pytest.mark.django_db
def test_list_renders_for_authenticated(client):
    _incident()
    client.force_login(_user("viewer"))
    resp = client.get("/ui/incidents/")
    assert resp.status_code == 200
    assert b"disk full" in resp.content


@pytest.mark.django_db
def test_list_htmx_returns_rows_partial_with_filters(client):
    _incident()
    client.force_login(_user("viewer2"))
    resp = client.get("/ui/incidents/?status=OPEN&tier=T1", HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    assert b'id="incident-results"' in resp.content
    assert b"<html" not in resp.content


@pytest.mark.django_db
def test_list_search_filters_by_title_and_number(client):
    """The q box matches either human key: free text on the title, INC-… on the number (#47)."""
    a = make_incident(source="t", title="Checkout latency spike", dedupe_key="q1")
    b = make_incident(source="t", title="Login errors", dedupe_key="q2")
    client.force_login(User.objects.create(username="searcher"))
    html = client.get("/ui/incidents/?q=checkout").content.decode()
    assert a.title in html
    assert b.title not in html
    html = client.get(f"/ui/incidents/?q={b.number}").content.decode()
    assert b.title in html
    assert a.title not in html


def _act(client, inc, action, **extra):
    inc.refresh_from_db()
    return client.post(f"/ui/assessments/{inc.id}/incident-action/",
                       {"action": action, "expected_tier": inc.current_tier, **extra})


@pytest.mark.django_db
def test_direct_intake_opens_the_case_page(client):
    """#75: a case opened straight at the incident stage uses the same case page as every other."""
    inc = _incident()
    client.force_login(_user("viewer3"))
    resp = client.get(f"/ui/incidents/{inc.id}/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert 'data-testid="assessment-history"' in body
    assert "Opened as an incident" in body
    assert 'aria-label="Incident actions"' not in body  # no tier, no actions
    assert client.get(f"/ui/cases/{inc.id}/")["Location"] == f"/ui/assessments/{inc.id}/"


@pytest.mark.django_db
def test_annotate_transition_and_event_with_tag(client):
    inc = _incident(Tier.T1)
    client.force_login(_user("t3", "T3"))
    _act(client, inc, "escalate")  # creates a Transition
    t = inc.transitions.first()
    ev = services.add_note(inc, actor="t3", body="note")
    r1 = client.post(f"/ui/incidents/{inc.id}/annotate/",
                     {"target": f"transition:{t.id}", "tag": "unexpected", "body": "should not have fired"})
    r2 = client.post(f"/ui/incidents/{inc.id}/annotate/",
                     {"target": f"case_event:{ev.id}", "tag": "root-cause", "body": "here"})
    assert r1["Location"] == f"/ui/assessments/{inc.id}/"
    assert r2["Location"] == f"/ui/assessments/{inc.id}/#event-{ev.id}"
    assert t.annotations.get().tag == "unexpected"
    assert ev.annotations.get().tag == "root-cause"
    assert "+ annotate" in client.get(f"/ui/assessments/{inc.id}/").content.decode()


@pytest.mark.django_db
def test_annotate_invalid_target_is_noop(client):
    inc = _incident()
    client.force_login(_user("annot"))
    for bad in ["transition:999999", "event:nope", "bogus:1", ""]:
        resp = client.post(f"/ui/incidents/{inc.id}/annotate/", {"target": bad, "tag": "note", "body": "x"})
        assert resp.status_code == 302
    assert Annotation.objects.count() == 0


@pytest.mark.django_db
def test_annotate_rejects_bad_tag(client):
    inc = _incident(Tier.T1)
    client.force_login(_user("t3b", "T3"))
    ev = services.add_note(inc, actor="t3b", body="n")
    client.post(f"/ui/incidents/{inc.id}/annotate/", {"target": f"case_event:{ev.id}", "tag": "nonsense", "body": "x"})
    assert ev.annotations.count() == 0


@pytest.mark.django_db
def test_rca_export_downloads_markdown(client):
    inc = _incident(Tier.T1, title="disk full")
    client.force_login(_user("t3c", "T3"))
    _act(client, inc, "escalate")
    ev = services.add_note(inc, actor="t3c", body="tail of the log")
    services.annotate_event(ev, author=None, body="root here", tag=AnnotationTag.ROOT_CAUSE)
    resp = client.get(f"/ui/incidents/{inc.id}/rca.md")
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("text/markdown")
    assert f"rca-{inc.id}.md" in resp["Content-Disposition"]
    body = resp.content.decode()
    assert "# RCA — disk full" in body
    assert "escalated T1→T2" in body
    assert "tail of the log" in body
    assert "root here" in body


@pytest.mark.django_db
def test_ack_escalate_resolve_authorized(client):
    inc = _incident(Tier.T1)
    client.force_login(_user("t3", "T3"))  # senior — can act at any tier
    page = client.get(f"/ui/incidents/{inc.id}/").content.decode()
    assert 'aria-label="Incident actions"' in page
    assert "Escalate to T2…" in page
    assert _act(client, inc, "ack").status_code == 302
    inc.refresh_from_db()
    assert inc.acknowledged_at is not None
    _act(client, inc, "escalate", reason="needs the database team")
    inc.refresh_from_db()
    assert inc.current_tier == Tier.T2
    assert inc.transitions.get(to_tier=Tier.T2).reason == "needs the database team"
    _act(client, inc, "resolve")  # no reason: still resolves
    inc.refresh_from_db()
    assert inc.engine_status == Status.RESOLVED


@pytest.mark.django_db
def test_action_forbidden_for_lower_tier(client):
    inc = _incident(Tier.T3)
    client.force_login(_user("t1", "T1"))
    assert _act(client, inc, "ack").status_code == 403
    assert 'aria-label="Incident actions"' not in client.get(f"/ui/incidents/{inc.id}/").content.decode()


@pytest.mark.django_db
def test_escalate_real_mode_waits_for_the_commit(client, settings, monkeypatch):
    """Cloud mode: escalate only sends the outcome; the page waits on the state it's leaving and
    reloads when the commit Lambda moves it (ADR-007, platform#64)."""
    settings.ESCALATION_LOCAL_MODE = False
    from incidents import escalation
    monkeypatch.setattr(escalation, "send_outcome", lambda *a, **k: None)
    inc = _incident(Tier.T1)
    client.force_login(_user("t1b", "T1"))
    assert _act(client, inc, "escalate").status_code == 409  # no execution yet: nothing to signal
    inc.escalation_execution_arn = "arn:aws:states:local:0:execution:x"
    inc.save(update_fields=["escalation_execution_arn"])
    resp = _act(client, inc, "escalate")
    inc.refresh_from_db()
    assert inc.current_tier == Tier.T1  # unchanged; commit Lambda owns it
    assert resp["Location"] == f"/ui/assessments/{inc.id}/?awaiting=T1:{Status.OPEN}"
    page = client.get(resp["Location"]).content.decode()
    assert 'data-testid="transition-pending"' in page
    assert 'data-testid="transition-pending"' not in client.get(f"/ui/assessments/{inc.id}/?awaiting=T2:x").content.decode()
    poll = f"/ui/assessments/{inc.id}/transition/"
    assert client.get(poll, {"await": f"T1:{Status.OPEN}"}).status_code == 204
    services.escalate(inc.id, actor="9")
    assert client.get(poll, {"await": f"T1:{Status.OPEN}"})["HX-Refresh"] == "true"


@pytest.mark.django_db
def test_escalate_emits_system_event():
    inc = _incident(Tier.T1)
    services.escalate(inc.id, actor="7")
    sys_ev = inc.history.get(kind="system_event")
    assert "Escalated T1→T2" in sys_ev.body
    assert sys_ev.data["to_tier"] == "T2"


@pytest.mark.django_db
def test_auto_escalate_narrative_and_ai_post():
    inc = _incident(Tier.T1)
    from incidents.models import Transition
    services.escalate(inc.id, actor=Transition.SYSTEM_ACTOR)
    sys_ev = inc.history.get(kind="system_event")
    assert "Auto-escalated (SLA breach)" in sys_ev.body
    assert sys_ev.data["auto"] is True
    ai = services.post_ai_event(inc, body="likely OOM in worker", data={"confidence": 0.7})
    assert ai.type == "ai"
    assert ai.actor == "argus"


@pytest.mark.django_db
def test_str_reprs():
    inc = _incident(Tier.T1)
    user = _user("author1")
    ev = TimelineEvent.objects.create(record=inc, type="note", actor="author1", body="x")
    assert "note by author1" in str(ev)
    a = services.annotate_event(ev, author=user, body="y", tag=AnnotationTag.UNEXPECTED)
    assert "unexpected" in str(a)
    assert "author1" in str(a)
    assert "unknown" in str(services.annotate_event(ev, author=None, body="z"))


@pytest.mark.django_db
def test_rca_no_events_section():
    inc = _incident(Tier.T1)
    md = services.rca_markdown(inc)
    assert "_(no events)_" in md
    assert "_(none flagged)_" in md


def test_no_multiline_template_comments():
    """Django {# #} comments are SINGLE-LINE — a multi-line one renders as literal page text.
    This has shipped visible comment-text to the browser three separate times; never again."""
    import pathlib
    import re

    base = pathlib.Path(__file__).resolve().parent.parent / "templates"
    bad = []
    for path in base.rglob("*.html"):
        for m in re.finditer(r"\{#.*?#\}", path.read_text(), re.S):
            if "\n" in m.group(0):
                bad.append(f"{path.name}: {m.group(0)[:60]!r}")
    assert bad == [], f"multi-line {{# #}} comments render as page text: {bad}"
