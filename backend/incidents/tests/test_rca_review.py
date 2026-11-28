"""The RCA review stage (#79): sections and their states, T2 drafts / T3 approves and finalizes, bulk
apply and approve with reasons, exports, and the same rules on the page and the API."""
import pytest
from django.contrib.auth.models import Group, User
from django.test import Client
from rest_framework.test import APIClient

from incidents import rca, rca_ai, services
from incidents.models import RcaComment
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db


def _user(name, tier=None):
    user = User.objects.create_user(name)
    if tier:
        user.groups.add(Group.objects.get_or_create(name=tier)[0])
    return user


@pytest.fixture
def team():
    return {"t1": _user("t1", "T1"), "t2": _user("t2", "T2"), "t3": _user("t3", "T3")}


@pytest.fixture
def case(settings):
    settings.ESCALATION_LOCAL_MODE = True
    return make_incident(title="Checkout errors")


def _resolve(case):
    services.set_review(case.pk, user=User.objects.get(username="t2"), needed=True)
    services.resolve(case.pk, actor="1", reason="fixed")
    case.refresh_from_db()


def _write_all(case, user):
    for key in rca.KEYS:
        rca.edit(case, key, user=user, body=f"{key} text")


def test_sections_start_empty_and_only_t2_up_works_them(case, team):
    state = rca.state(case)
    assert [s["key"] for s in state["sections"]] == rca.KEYS
    assert {s["state"] for s in state["sections"]} == {"empty"}
    with pytest.raises(PermissionError, match="T2 or T3"):
        rca.edit(case, "summary", user=team["t1"], body="x")
    with pytest.raises(ValueError, match="Unknown section"):
        rca.edit(case, "nope", user=team["t2"], body="x")
    assert rca.edit(case, "summary", user=team["t2"], body="  ").state == "empty"
    never_incident, _ = __import__("incidents.assessments", fromlist=["receive"]).receive(
        title="t", source="s", signal="x")
    with pytest.raises(ValueError, match="once it has been an incident"):
        rca.edit(never_incident, "summary", user=team["t2"], body="x")


def test_ai_drafts_wait_to_be_applied_and_bulk_reports_skips(case, team, settings):
    settings.RCA_AI_PROVIDER = "stub"
    rca.edit(case, "summary", user=team["t2"], body="Written by hand.")
    drafted = rca.draft(case, user=team["t2"])
    assert "summary" not in drafted
    assert len(drafted) == len(rca.KEYS) - 1
    assert next(s for s in rca.state(case)["sections"] if s["key"] == "impact")["state"] == "ai_draft"
    result = rca.apply(case, ["impact", "summary"], user=team["t2"])
    assert result == {"applied": ["impact"], "skipped": [{"section": "summary", "reason": "no AI draft waiting"}]}
    with pytest.raises(ValueError, match="Unknown section"):
        rca.apply(case, ["bogus"], user=team["t2"])
    assert case.history.filter(kind="rca_ai_drafted").exists()


def test_ai_draft_failure_changes_nothing(case, team, settings, monkeypatch):
    def boom(_):
        raise rca_ai.DraftError("model down")
    monkeypatch.setattr(rca_ai, "draft", boom)
    with pytest.raises(rca_ai.DraftError):
        rca.draft(case, user=team["t2"])
    assert {s["state"] for s in rca.state(case)["sections"]} == {"empty"}


def test_t3_approves_requests_changes_and_finalizes(case, team):
    _write_all(case, team["t2"])
    with pytest.raises(PermissionError, match="Only T3"):
        rca.approve(case, "all", user=team["t2"])
    rca.request_changes(case, "five_whys", user=team["t3"], body="Add the deploy time.")
    assert RcaComment.objects.get().kind == "changes_requested"
    with pytest.raises(ValueError, match="Say what"):
        rca.request_changes(case, "summary", user=team["t3"], body=" ")
    result = rca.approve(case, "all", user=team["t3"])
    assert result["skipped"] == [{"section": "five_whys", "reason": "changes requested; edit it first"}]
    with pytest.raises(rca.RcaBlocked, match="Resolve the incident"):
        rca.finalize(case, user=team["t3"])
    _resolve(case)
    with pytest.raises(rca.RcaBlocked) as blocked:
        rca.finalize(case, user=team["t3"])
    assert blocked.value.blocking == ["five_whys"]
    rca.edit(case, "five_whys", user=team["t2"], body="1. … 3. deployed at 20:16")
    rca.comment(case, "five_whys", user=team["t2"], body="Updated.")
    with pytest.raises(ValueError, match="comment first"):
        rca.comment(case, "five_whys", user=team["t2"], body="")
    assert rca.approve(case, ["five_whys", "summary"], user=team["t3"])["skipped"] == [
        {"section": "summary", "reason": "already approved"}]
    rca.finalize(case, user=team["t3"])
    case.refresh_from_db()
    assert case.stage == "closed"
    with pytest.raises(ValueError, match="final"):
        rca.edit(case, "summary", user=team["t2"], body="late change")


def test_editing_an_approved_section_needs_re_approval(case, team):
    rca.edit(case, "summary", user=team["t2"], body="v1")
    rca.approve(case, ["summary"], user=team["t3"])
    section = rca.edit(case, "summary", user=team["t2"], body="v2")
    assert (section.state, section.approved_by) == ("drafted", None)
    assert rca.approve(case, ["impact"], user=team["t3"])["skipped"] == [
        {"section": "impact", "reason": "nothing written yet"}]
    with pytest.raises(ValueError, match="Nothing is written"):
        rca.request_changes(case, "impact", user=team["t3"], body="x")


def test_exports_and_legal_clearance(case, team):
    _write_all(case, team["t2"])
    name, pdf = rca.export(case, "internal", user=team["t2"])
    assert name.endswith("-rca-internal.pdf")
    assert pdf.startswith(b"%PDF")
    with pytest.raises(rca.RcaBlocked, match="partner version"):
        rca.export(case, "external", user=team["t2"])
    with pytest.raises(ValueError, match="internal or external"):
        rca.export(case, "public", user=team["t2"])
    with pytest.raises(ValueError, match="Finalize"):
        rca.clear_legal(case, user=team["t3"], note="x")
    _resolve(case)
    rca.approve(case, "all", user=team["t3"])
    rca.finalize(case, user=team["t3"])
    with pytest.raises(PermissionError, match="T3 or an admin"):
        rca.clear_legal(case, user=team["t2"], note="x")
    with pytest.raises(ValueError, match="who in legal"):
        rca.clear_legal(case, user=team["t3"], note=" ")
    rca.clear_legal(case, user=team["t3"], note="legal (J. Ortiz) by email")
    assert rca.export(case, "external", user=team["t2"])[1].startswith(b"%PDF")
    assert case.history.filter(kind="rca_exported").count() == 2
    state = rca.state(case)
    assert state["due"]["rca_to_t3"]
    assert state["legal_note"] == "legal (J. Ortiz) by email"


def test_the_rca_tab_runs_the_same_steps(case, team, settings):
    settings.RCA_AI_PROVIDER = "stub"
    page = Client()
    page.force_login(team["t2"])
    tab = page.get(f"/ui/assessments/{case.pk}/?tab=rca").content.decode()
    assert "Draft empty sections with AI" in tab
    assert "Finalize RCA" not in tab
    url = f"/ui/assessments/{case.pk}/rca/step/"
    for step in ("draft", "apply", "send"):
        assert page.post(url, {"step": step}).status_code == 302
    assert page.post(url, {"step": "approve"}).status_code == 403
    assert page.post(url, {"step": "bogus"}).status_code == 400
    _resolve(case)
    page.force_login(team["t3"])
    assert "Finalize RCA" in page.get(f"/ui/assessments/{case.pk}/?tab=rca").content.decode()
    assert page.post(url, {"step": "changes", "section": "impact", "body": "be specific"}).status_code == 302
    assert page.post(url, {"step": "approve"}).status_code == 302
    page.post(url, {"step": "finalize"})  # blocked by impact: flashed, not an error page
    assert rca.state(case)["state"] == "review"
    rca.edit(case, "impact", user=team["t2"], body="3.1% of checkouts for 37 minutes")
    page.post(url, {"step": "approve"})
    page.post(url, {"step": "finalize"})
    assert rca.state(case)["state"] == "final"
    assert page.post(url, {"step": "legal", "note": "cleared"}).status_code == 302
    assert page.get(f"/ui/assessments/{case.pk}/rca.pdf?version=external")["Content-Type"] == "application/pdf"
    assert page.get(f"/ui/assessments/{case.pk}/rca.pdf?version=public").status_code == 409
    page.force_login(team["t1"])
    assert page.get(f"/ui/assessments/{case.pk}/rca.pdf").status_code == 403


def test_the_api_runs_the_same_steps(case, team, settings):
    settings.RCA_AI_PROVIDER = "stub"
    api = APIClient()
    api.force_authenticate(team["t2"])
    base = f"/api/cases/{case.number}/rca"
    assert api.post(f"{base}/sections/summary/", {"body": "One line."}, format="json").status_code == 200
    assert api.post(f"{base}/sections/nope/", {"body": "x"}, format="json").status_code == 400
    assert api.post(f"{base}/draft/", format="json").json()["drafted"]
    applied = api.post(f"{base}/apply/", {"sections": "all"}, format="json").json()
    assert "impact" in applied["applied"]
    assert api.post(f"{base}/sections/impact/comment/", {"body": "ok"}, format="json").status_code == 200
    assert api.post(f"{base}/send/", format="json").json()["rca"]["state"] == "review"
    assert api.post(f"{base}/approve/", format="json").status_code == 403
    assert api.get(f"{base}/export/?version=internal")["Content-Type"] == "application/pdf"
    assert api.get(f"{base}/export/?version=external").status_code == 409
    assert api.get(f"{base}/export/?version=x").status_code == 400
    api.force_authenticate(team["t3"])
    assert api.post(f"{base}/sections/impact/request-changes/", {"body": "numbers"}, format="json").status_code == 200
    api.post(f"{base}/approve/", format="json")
    blocked = api.post(f"{base}/finalize/", format="json")
    assert blocked.status_code == 409
    assert blocked.json()["blocking"] == []  # not resolved yet
    _resolve(case)
    blocked = api.post(f"{base}/finalize/", format="json")
    assert blocked.json()["blocking"] == ["impact"]
    assert api.post(f"{base}/legal-clearance/", {"note": "x"}, format="json").status_code == 400
    api.force_authenticate(team["t1"])
    assert api.get(f"{base}/export/").status_code == 403


def test_api_reports_ai_failures(case, team, monkeypatch):
    def boom(_):
        raise rca_ai.DraftError("model down")
    monkeypatch.setattr(rca_ai, "draft", boom)
    api = APIClient()
    api.force_authenticate(team["t2"])
    assert api.post(f"/api/cases/{case.number}/rca/draft/", format="json").status_code == 502
