"""Unit tests for generic record links (ADR-031 Cluster 4): the RecordLink table + services +
the shared /ui linking block. Links cross record types (case/problem) — hermetic."""
import pytest
from django.contrib.auth.models import User
from django.test import Client

from incidents import services
from incidents.tests.factories import incidents, make_incident
from incidents.models import LinkKind, Problem, RecordLink, Tier


@pytest.fixture
def client():
    return Client()


def _user(username="linker"):
    return User.objects.create(username=username)


def _incident(**kw):
    data = dict(source="sumo", payload={}, title="disk full",
                dedupe_key=f"lnk-{incidents().count()}", current_tier=Tier.T1)
    data.update(kw)
    return make_incident(**data)


# --- number resolution ----------------------------------------------------

@pytest.mark.django_db
def test_record_for_number_resolves_each_type():
    inc, prb = _incident(), Problem.objects.create(title="p")
    assert services.record_for_number(inc.number) == inc
    assert services.record_for_number(prb.number.lower()) == prb  # case-insensitive


@pytest.mark.django_db
def test_record_for_number_bad_input():
    assert services.record_for_number("") is None
    assert services.record_for_number("XYZ-0001") is None   # unknown prefix
    assert services.record_for_number("CASE-0000-9999") is None  # no such record
    assert services.record_for_number("INC-0001") is None   # retired prefix (ADR-069)


@pytest.mark.django_db
def test_record_for_number_is_forgiving_about_padding():
    """Users type CASE-7, CASE-0007 or the full grouped form; all resolve to CASE-0000-0007."""
    inc = _incident()
    n = int(inc.number.split("-", 1)[1].replace("-", ""))
    assert services.record_for_number(f"CASE-{n}") == inc          # unpadded
    assert services.record_for_number(f"case-{n:03d}") == inc      # under-padded + lowercase
    assert services.record_for_number(f"  CASE-{n:04d}  ") == inc  # whitespace, no group dash
    assert services.record_for_number(f"CASE-{n:08d}") == inc      # eight digits, no dash
    assert services.record_for_number(inc.number) == inc            # canonical
    assert services.record_for_number("NOPE-7") is None
    assert services.record_for_number("CASE-x") is None


def test_numbers_are_two_groups_of_four_and_grow_past_eight_digits():
    from incidents import numbering
    assert numbering.format_number("CASE", 42) == "CASE-0000-0042"
    assert numbering.format_number("CASE", 10_000) == "CASE-0001-0000"
    assert numbering.format_number("PRB", 123_456_789) == "PRB-12345-6789"
    assert numbering.canonical("case-0001-0000") == "CASE-0001-0000"
    assert numbering.canonical("") is None


# --- linking --------------------------------------------------------------

@pytest.mark.django_db
def test_link_records_creates_and_narrates_both_sides():
    inc, prb = _incident(), Problem.objects.create(title="root cause")
    link, created = services.link_records(inc, prb, kind=LinkKind.CAUSED_BY, actor="alice")
    assert created
    assert link is not None
    assert inc.history.filter(kind="system_event", body__contains="caused by").exists()
    assert prb.events.filter(type="system").exists()
    # idempotent on the exact tuple
    link2, created2 = services.link_records(inc, prb, kind=LinkKind.CAUSED_BY, actor="alice")
    assert not created2
    assert link2.id == link.id
    assert RecordLink.objects.count() == 1


@pytest.mark.django_db
def test_link_refuses_self_and_defaults_bad_kind():
    inc = _incident()
    link, created = services.link_records(inc, inc, kind=LinkKind.RELATES_TO)
    assert link is None
    assert not created
    prb = Problem.objects.create(title="p")
    link, _ = services.link_records(inc, prb, kind="not-a-kind")
    assert link.kind == LinkKind.RELATES_TO


@pytest.mark.django_db
def test_links_for_reports_direction():
    inc, prb = _incident(), Problem.objects.create(title="p")
    services.link_records(inc, prb, kind=LinkKind.RELATES_TO)
    out = services.links_for(inc)
    assert len(out) == 1
    assert out[0]["direction"] == "out"
    assert out[0]["other"] == prb
    inn = services.links_for(prb)
    assert len(inn) == 1
    assert inn[0]["direction"] == "in"
    assert inn[0]["other_label"] == inc.number


@pytest.mark.django_db
def test_unlink():
    inc, prb = _incident(), Problem.objects.create(title="p")
    link, _ = services.link_records(inc, prb, kind=LinkKind.BLOCKS)
    assert services.unlink(link.id) is True
    assert services.unlink(link.id) is False  # already gone
    assert RecordLink.objects.count() == 0


# --- UI -------------------------------------------------------------------

@pytest.mark.django_db
def test_link_add_via_ui_then_remove(client):
    client.force_login(_user())
    inc, other = _incident(), _incident()
    resp = client.post("/ui/links/add/", {
        "from_number": inc.number, "to_number": other.number, "kind": LinkKind.RELATES_TO,
    })
    assert resp["Location"] == f"/ui/cases/{inc.id}/"
    link = RecordLink.objects.get()
    # the source detail page renders the link block
    body = client.get(f"/ui/incidents/{inc.id}/").content.decode()
    assert other.number in body
    assert "relates to" in body
    resp = client.post(f"/ui/links/{link.id}/remove/", {"from_number": inc.number})
    assert resp["Location"] == f"/ui/cases/{inc.id}/"
    assert RecordLink.objects.count() == 0


@pytest.mark.django_db
def test_link_add_bad_target_is_noop(client):
    client.force_login(_user())
    inc = _incident()
    resp = client.post("/ui/links/add/", {"from_number": inc.number, "to_number": "PRB-0000-9999", "kind": "relates_to"})
    assert resp["Location"] == f"/ui/cases/{inc.id}/"
    assert not RecordLink.objects.exists()


@pytest.mark.django_db
def test_link_add_flashes_feedback_for_every_outcome(client):
    """Success / not-found / already-linked / self-link each flash a message (no silent no-ops)."""
    client.force_login(_user())
    inc, rca = _incident(), _incident()

    def msgs(to_number):
        r = client.post("/ui/links/add/",
                        {"from_number": inc.number, "to_number": to_number, "kind": "relates_to"}, follow=True)
        return [m.message for m in r.context["messages"]]

    assert any("Linked" in m for m in msgs(rca.number.lower()))      # success (+ forgiving case)
    assert any("already linked" in m for m in msgs(rca.number))      # duplicate
    assert any("itself" in m for m in msgs(inc.number))              # self-link
    assert any("No record found" in m for m in msgs("PRB-0000-9999"))     # not found


@pytest.mark.django_db
def test_link_add_bad_source_falls_back_to_list(client):
    client.force_login(_user())
    resp = client.post("/ui/links/add/", {"from_number": "CASE-0000-9999", "to_number": "CASE-0000-9999", "kind": "relates_to"})
    assert resp["Location"] == "/ui/incidents/"


@pytest.mark.django_db
def test_problem_detail_renders_link_block(client):
    client.force_login(_user())
    prb = Problem.objects.create(title="p")
    assert "Add link" in client.get(f"/ui/problems/{prb.id}/").content.decode()


@pytest.mark.django_db
def test_link_add_redirects_to_problem_source(client):
    client.force_login(_user())
    prb, inc = Problem.objects.create(title="p"), _incident()
    resp = client.post("/ui/links/add/", {"from_number": prb.number, "to_number": inc.number, "kind": "relates_to"})
    assert resp["Location"] == f"/ui/problems/{prb.id}/"


@pytest.mark.django_db
def test_link_remove_bad_source_falls_back_to_list(client):
    client.force_login(_user())
    inc, prb = _incident(), Problem.objects.create(title="p")
    link, _ = services.link_records(inc, prb, kind=LinkKind.RELATES_TO)
    resp = client.post(f"/ui/links/{link.id}/remove/", {"from_number": "CASE-0000-9999"})
    assert resp["Location"] == "/ui/incidents/"


@pytest.mark.django_db
def test_recordlink_str():
    inc, prb = _incident(), Problem.objects.create(title="p")
    link, _ = services.link_records(inc, prb, kind=LinkKind.CAUSED_BY)
    assert "caused_by" in str(link)
