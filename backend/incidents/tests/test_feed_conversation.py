"""Two-way status feeds (ADR-079): Watch asks a customer's feed to verify impact or recovery, and the
customer answers or sends messages, which land on the case as customer-reported evidence. Customer
names here are invented."""
import pytest
from django.contrib.auth.models import User
from django.test import Client

from incidents import apikeys, communications, feed, mcp_events, mcp_server, operations_api
from incidents.models import Case, CaseStage, FeedReply, FeedSubscriber
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _secret(settings):
    settings.API_KEY_SECRET = "conversation-secret"


@pytest.fixture
def acme():
    return FeedSubscriber.objects.create(name="Acme", slug="acme", customers=["acme-co"])


def _case(**kw):
    return make_incident(title="checkout errors", customer="acme-co", service="checkout", **kw)


def _ask(case, verify="impact", recipients=("feed:acme",)):
    row = communications.draft(case.pk, actor="t1a", subject="Supplier degraded", body="Please check.",
                               recipients=list(recipients), verify=verify)
    communications.send(row.pk, actor="t1a")
    return str(row.pk)


# --- Watch asks ---

def test_a_request_needs_a_feed_and_a_known_kind(acme):
    case = _case()
    with pytest.raises(ValueError, match="add a feed:<name> recipient"):
        communications.draft(case.pk, actor="t1a", subject="s", body="b", recipients=["ops@customer.example"],
                             verify="impact")
    with pytest.raises(ValueError, match="impact, recovery, or empty"):
        communications.draft(case.pk, actor="t1a", subject="s", body="b", recipients=["feed:acme"], verify="vibes")


def test_the_feed_entry_and_event_carry_the_request(acme):
    request_id = _ask(_case())
    [update] = feed.updates_for(acme)["updates"]
    assert update["request"] == {"verify": "impact", "request_id": request_id}
    delivery = acme.deliveries.get()
    assert mcp_events.occurrence(delivery)["data"]["request"]["verify"] == "impact"
    plain = _case()
    row = communications.draft(plain.pk, actor="t1a", subject="s", body="b", recipients=["feed:acme"])
    communications.send(row.pk, actor="t1a")
    assert "request" not in feed.updates_for(acme)["updates"][1]


def test_an_edit_keeps_the_request_unless_it_changes_it(acme):
    row = communications.draft(_case().pk, actor="t1a", subject="s", body="b", recipients=["feed:acme"],
                               verify="impact")
    communications.edit(row.pk, actor="t1a", expected_version=1, subject="s2", body="b", recipients=["feed:acme"],
                        auto_send=False)
    assert row.revisions.get(version=2).verify == "impact"
    communications.edit(row.pk, actor="t1a", expected_version=2, subject="s3", body="b", recipients=["feed:acme"],
                        auto_send=False, verify="")
    assert row.revisions.get(version=3).verify == ""


def test_the_api_edit_keeps_or_changes_the_request(acme):
    user = User.objects.create_superuser("boss", password="pw")
    row = communications.draft(_case().pk, actor="t1a", subject="s", body="b", recipients=["feed:acme"],
                               verify="recovery")
    fields = {"subject": "s2", "body": "b", "recipients": "feed:acme"}
    code, body = operations_api.perform_communication(user, row, "edit", {**fields, "expected_version": 1})
    assert (code, body["verify"]) == (200, "recovery")
    code, body = operations_api.perform_communication(user, row, "edit",
                                                      {**fields, "expected_version": 2, "verify": ""})
    assert (code, body["verify"]) == (200, "")


# --- the customer answers ---

def test_an_answer_lands_on_the_case_and_is_announced(acme, django_capture_on_commit_callbacks, monkeypatch):
    emitted = []
    monkeypatch.setattr(feed.events, "emit", lambda name, data: emitted.append((name, data)))
    case = _case()
    request_id = _ask(case)
    with django_capture_on_commit_callbacks(execute=True):
        reply = feed.answer(acme, request_id, "Affected", "checkout errors at 4% since 13:50")
    assert (reply.verify, reply.verdict, reply.request_id) == ("impact", "affected", reply.request.pk)
    event = case.history.get(kind="customer_answer")
    assert event.actor == "feed:acme"
    assert "Acme answered the impact check: affected." in event.body
    assert "4% since 13:50" in event.body
    assert event.data["customer_reported"] is True
    assert emitted == [("case.customer_reported", {"case": case.number, "subscriber": "acme", "kind": "answer",
                                                   "verify": "impact", "verdict": "affected", "reply_id": reply.pk})]


@pytest.mark.parametrize("request_id,verdict,error", [
    ("not-a-uuid", "affected", LookupError),
    ("00000000-0000-0000-0000-000000000000", "affected", LookupError),
    (None, "recovered", ValueError),  # a recovery verdict for an impact check
])
def test_bad_answers_are_refused(acme, request_id, verdict, error):
    real = _ask(_case())
    with pytest.raises(error):
        feed.answer(acme, request_id or real, verdict)


def test_a_request_from_another_feed_or_without_a_request_is_unknown(acme):
    globex = FeedSubscriber.objects.create(name="Globex", slug="globex", customers=["globex"])
    theirs = _ask(make_incident(title="x", customer="globex", service="s"), recipients=("feed:globex",))
    with pytest.raises(LookupError):
        feed.answer(acme, theirs, "affected")
    case = _case()
    row = communications.draft(case.pk, actor="t1a", subject="s", body="b", recipients=["feed:acme"])
    communications.send(row.pk, actor="t1a")
    with pytest.raises(LookupError):
        feed.answer(acme, str(row.pk), "affected")
    assert globex.replies.count() == 0


def test_still_affected_after_we_resolved_opens_a_linked_assessment(acme):
    from incidents import services
    case = _case(stage=CaseStage.CLOSED)
    request_id = _ask(case, verify="recovery")
    feed.answer(acme, request_id, "still_affected", "payments still failing for EU users")
    new = Case.objects.exclude(pk=case.pk).get()
    assert (new.stage, new.customer, new.service, new.source) == (CaseStage.ASSESSING, "acme-co", "checkout", "customer")
    assert any(row["other_label"].startswith(case.number) for row in services.links_for(new))
    assert case.history.filter(kind="related_signal").exists()


def test_still_affected_on_an_open_case_opens_nothing_new(acme):
    case = _case()
    feed.answer(acme, _ask(case, verify="recovery"), "still_affected")
    assert Case.objects.count() == 1


def test_messages_are_scoped_bounded_and_rate_limited(acme, monkeypatch):
    case = _case()
    _ask(case)
    reply = feed.message(acme, case.number.lower(), "Is search affected too?")
    assert reply.kind == FeedReply.MESSAGE
    assert case.history.filter(kind="customer_message").exists()
    elsewhere = _case().number
    with pytest.raises(LookupError, match="No case"):
        feed.message(acme, elsewhere, "not on my feed")
    with pytest.raises(ValueError, match="empty"):
        feed.message(acme, case.number, "   ")
    with pytest.raises(ValueError, match="4000 characters"):
        feed.message(acme, case.number, "x" * 4001)
    monkeypatch.setattr(feed, "MAX_REPLIES_PER_HOUR", 1)
    with pytest.raises(ValueError, match="in the last hour"):
        feed.message(acme, case.number, "one more")


def test_verification_shows_what_each_customer_says(acme):
    case = _case()
    impact = _ask(case)
    assert feed.verification(case) == [{"feed": "acme", "impact": "asked, no answer yet", "recovery": None}]
    feed.answer(acme, impact, "affected", "first look")
    feed.answer(acme, impact, "not_affected", "false alarm on our side")
    [row] = feed.verification(case)
    assert (row["impact"]["verdict"], row["impact"]["details"]) == ("not_affected", "false alarm on our side")


# --- surfaces ---

def test_feed_write_api():
    sub = FeedSubscriber.objects.create(name="Acme", slug="acme", customers=["acme-co"])
    case = _case()
    request_id = _ask(case)
    client = Client()
    auth = {"HTTP_AUTHORIZATION": f"Bearer {apikeys.feed_key_for(sub)}", "content_type": "application/json"}
    response = client.post("/api/feed/answers/", {"request_id": request_id, "verdict": "affected"}, **auth)
    assert (response.status_code, response.json()["verdict"]) == (201, "affected")
    response = client.post("/api/feed/messages/", {"case": case.number, "body": "hi"}, **auth)
    assert (response.status_code, response.json()["kind"]) == (201, "message")
    assert client.post("/api/feed/messages/", {"case": "CASE-9999-9999", "body": "hi"}, **auth).status_code == 404
    assert client.post("/api/feed/answers/", {"request_id": request_id, "verdict": "meh"}, **auth).status_code == 400
    assert client.post("/api/feed/answers/", "[1]", **auth).status_code == 400
    assert client.post("/api/feed/answers/", "{nope", **auth).status_code == 400
    assert client.post("/api/feed/answers/", {}, content_type="application/json").status_code == 401
    assert client.get("/api/feed/answers/", **auth).status_code == 405


def test_feed_write_tools_over_mcp(acme):
    case = _case()
    request_id = _ask(case)
    assert "error" in mcp_server.answer_request(request_id, "affected")  # no feed principal
    tokens = [(mcp_server._feed_subscriber, mcp_server._feed_subscriber.set(acme.pk)),
              (mcp_server._principal, mcp_server._principal.set(None))]
    try:
        assert mcp_server.answer_request(request_id, "affected", "4%")["verdict"] == "affected"
        assert mcp_server.send_message(case.number, "anything else?")["kind"] == "message"
        assert "error" in mcp_server.send_message("CASE-9999-9999", "hi")
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def test_get_case_shows_customer_verification(acme):
    case = _case()
    feed.answer(acme, _ask(case), "affected")
    user = User.objects.create_superuser("boss", password="pw")
    token = mcp_server._principal.set(user.pk)
    try:
        detail = mcp_server.get_case(case.number)
    finally:
        mcp_server._principal.reset(token)
    assert detail["customer_verification"][0]["impact"]["verdict"] == "affected"
