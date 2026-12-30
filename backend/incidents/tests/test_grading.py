"""Escalation correctness (ADR-050 as amended): timing measured from timestamps, judgment recorded
from a person + AI review session guided by the stored prompt; per-tier rates only."""
import asyncio
from datetime import timedelta

import pytest
from django.contrib.auth.models import Group, User
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from incidents import grading, mcp_server, modes, services
from incidents.models import Transition, TriageDecision
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def local(settings):
    settings.ESCALATION_LOCAL_MODE = True


def _user(name, tier=None):
    user = User.objects.create_user(name)
    if tier:
        user.groups.add(Group.objects.get_or_create(name=tier)[0])
    return user


def _resolved_case():
    """T1 acks, a person escalates to T2 after 9 minutes, the clock escalates T2 to T3, T3 resolves."""
    t1, t2 = _user("t1", "T1"), _user("t2", "T2")
    start = timezone.now() - timedelta(hours=2)
    case = make_incident(title="Checkout errors", promoted_at=start)
    services.acknowledge(case.id, actor=str(t1.pk))
    services.escalate(case.id, actor=str(t1.pk), reason="needs database access")
    services.escalate(case.id, actor="system:auto-escalation")
    services.resolve(case.id, actor=str(t2.pk), reason="failed over the primary")
    minutes = {("T1", "T1"): 2, ("T1", "T2"): 9, ("T2", "T3"): 45, ("T3", "T3"): 60}
    for row in case.transitions.all():
        Transition.objects.filter(pk=row.pk).update(at=start + timedelta(minutes=minutes[(row.from_tier, row.to_tier)]))
    case.refresh_from_db()
    return case, t1, t2


def test_the_record_measures_timing_and_marks_what_needs_judgment():
    case, *_ = _resolved_case()
    record = grading.record(case)
    escalations = [e for e in record["exits"] if e["kind"] == "escalation"]
    person, clock = escalations
    assert (person["from_tier"], person["by"], person["timing"], person["needs_judgment"]) == ("T1", "person", "on_time", True)
    assert person["acknowledged_in_tier"] is True
    assert person["seconds_in_tier"] == 9 * 60
    assert (clock["by"], clock["timing"], clock["needs_judgment"]) == ("clock", "unattended", False)
    assert record["exits"][-1]["kind"] == "resolution"
    assert record["fixed_at_tier"] == "T3"
    assert record["resolve_reason"] == "failed over the primary"
    assert "T1" in record["tier_roles"]


def test_a_person_who_escalates_late_is_marked_late_and_race_limits_apply():
    t1 = _user("t1", "T1")
    start = timezone.now() - timedelta(hours=1)
    case = make_incident(promoted_at=start)
    services.escalate(case.id, actor=str(t1.pk), reason="stuck")
    escalation = case.transitions.get(to_tier="T2")
    Transition.objects.filter(pk=escalation.pk).update(at=start + timedelta(minutes=13))  # 13 of 15 min
    assert grading.record(case)["exits"][0]["timing"] == "late"
    lead = _user("lead", "T2")
    modes.switch(lead, "race", "release")
    from incidents.models import OperatingModeWindow
    OperatingModeWindow.objects.update(started_at=start - timedelta(minutes=1))
    exit_ = grading.record(case)["exits"][0]
    assert (exit_["mode"], exit_["tier_limit_seconds"]) == ("race", 8 * 60)
    assert grading._mode_at(start - timedelta(hours=1)) == "highway"


def test_recording_grades_checks_who_what_and_when():
    case, t1, t2 = _resolved_case()
    person = next(e for e in grading.record(case)["exits"] if e["needs_judgment"])
    clock = next(e for e in grading.record(case)["exits"] if e["by"] == "clock")
    with pytest.raises(PermissionError, match="T2 or T3"):
        grading.record_grade(case, user=t1, subject="escalation", subject_id=person["id"], grade="warranted", justification="x")
    with pytest.raises(ValueError, match="escalation, triage or answer"):
        grading.record_grade(case, user=t2, subject="vibes", subject_id=1, grade="warranted", justification="x")
    with pytest.raises(ValueError, match="one of"):
        grading.record_grade(case, user=t2, subject="escalation", subject_id=person["id"], grade="missed", justification="x")
    with pytest.raises(ValueError, match="justification"):
        grading.record_grade(case, user=t2, subject="escalation", subject_id=person["id"], grade="warranted", justification=" ")
    with pytest.raises(ValueError, match="No escalation"):
        grading.record_grade(case, user=t2, subject="escalation", subject_id="nope", grade="warranted", justification="x")
    with pytest.raises(ValueError, match="the clock's"):
        grading.record_grade(case, user=t2, subject="escalation", subject_id=clock["id"], grade="warranted", justification="x")
    with pytest.raises(ValueError, match="No triage"):
        grading.record_grade(case, user=t2, subject="triage", subject_id="not-a-uuid", grade="correct", justification="x")
    grading.record_grade(case, user=t2, subject="escalation", subject_id=person["id"], grade="premature",
                         justification="first take", assisted_by="claude-opus-5-5")
    grading.record_grade(case, user=t2, subject="escalation", subject_id=person["id"], grade="warranted",
                         justification="failover needs T2 access")
    graded = next(e for e in grading.record(case)["exits"] if e["id"] == person["id"])
    assert graded["grade"]["grade"] == "warranted"  # the later grade supersedes
    assert case.history.filter(kind="escalation_graded").count() == 2
    open_case = make_incident()
    with pytest.raises(ValueError, match="resolved"):
        grading.record_grade(open_case, user=t2, subject="escalation", subject_id=1, grade="warranted", justification="x")


def test_triage_decisions_are_graded_on_the_same_terms_and_rates_are_per_tier():
    case, _, t2 = _resolved_case()
    decision = TriageDecision.objects.create(case=case, actor="system:t1-assistant", responsibility="internal",
                                             fault_domain="software", verdict="false_positive", confidence=0.7)
    grading.record_grade(case, user=t2, subject="triage", subject_id=str(decision.id), grade="missed",
                         justification="called a real outage a false positive")
    person = next(e for e in grading.record(case)["exits"] if e["needs_judgment"])
    grading.record_grade(case, user=t2, subject="escalation", subject_id=person["id"], grade="warranted", justification="ok")
    assert grading.record(case)["triage_decisions"][0]["grade"]["grade"] == "missed"
    rates = grading.rates([case])
    assert rates == {"judgment": {"T1": {"warranted": 1}},
                     "timing": {"T1": {"on_time": 1}, "T2": {"unattended": 1}},
                     "triage": {"missed": 1}}


def test_api_mcp_prompt_and_pages():
    case, t1, t2 = _resolved_case()
    person = next(e for e in grading.record(case)["exits"] if e["needs_judgment"])
    api = APIClient()
    api.force_authenticate(t2)
    assert api.get(f"/api/cases/{case.number}/escalation-record/").json()["fixed_at_tier"] == "T3"
    url = f"/api/cases/{case.number}/escalation-grades/"
    assert api.post(url, {"subject": "escalation", "subject_id": person["id"], "grade": "nah", "justification": "x"},
                    format="json").status_code == 400
    ok = api.post(url, {"subject": "escalation", "subject_id": person["id"], "grade": "warranted",
                        "justification": "needed failover", "assisted_by": "claude"}, format="json")
    assert ok.status_code == 201
    api.force_authenticate(t1)
    assert api.post(url, {"subject": "escalation", "subject_id": person["id"], "grade": "warranted",
                          "justification": "x"}, format="json").status_code == 403
    mcp_server._principal.set(t2.pk)
    assert mcp_server.get_escalation_record("CASE-0000-9999") == {"error": "no case 'CASE-0000-9999'"}
    assert mcp_server.get_escalation_record(case.number)["case"] == case.number
    assert mcp_server.record_escalation_grade("CASE-0000-9999", "escalation", "1", "warranted", "x") == {"error": "no case 'CASE-0000-9999'"}
    assert "error" in mcp_server.record_escalation_grade(case.number, "escalation", "1", "warranted", "x")
    assert "exits" in mcp_server.record_escalation_grade(case.number, "escalation", str(person["id"]), "warranted", "ok")
    prompts = asyncio.run(mcp_server.mcp.list_prompts())
    assert "grade_escalations" in [p.name for p in prompts]
    text = mcp_server.grade_escalations_prompt(case.number)
    assert "get_escalation_record" in text
    assert text.endswith(f"Start with {case.number}.")
    page = Client()
    page.force_login(t2)
    assert "Escalation correctness" in page.get("/ui/reports/").content.decode()
    page.force_login(t1)  # t1 escalated it, so t1 sees the grade on their settings page
    assert "needed failover" in page.get("/ui/settings/").content.decode()
