"""The answer and its measures (ADR-085, F-090): whose problem, how many it touches, what kind; time to
answer, answer quality and time to act, side by side."""
import asyncio
from datetime import timedelta

import pytest
from django.contrib.auth.models import Group, User
from django.utils import timezone
from rest_framework.test import APIClient

from incidents import answers, grading, mcp_server, operations_api
from incidents.assessments import append
from incidents.models import Case, CaseEvent
from incidents.operations_forms import AnswerForm
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db


def _user(name, tier):
    user = User.objects.create_user(name)
    user.groups.add(Group.objects.get_or_create(name=tier)[0])
    return user


def _case(minutes_ago=30, **kw):
    case = make_incident(title="Checkout errors", **kw)
    Case.objects.filter(pk=case.pk).update(created_at=timezone.now() - timedelta(minutes=minutes_ago))
    case.refresh_from_db()
    return case


def _at(case, kind, minutes_after_open):
    """Move the case's latest `kind` entry to a fixed time after it opened (history is append-only
    through the ORM, so a raw UPDATE)."""
    from django.db import connection
    event = case.history.filter(kind=kind).latest("pk")
    with connection.cursor() as cursor:
        cursor.execute(f"UPDATE {CaseEvent._meta.db_table} SET occurred_at = %s WHERE id = %s",
                       [case.created_at + timedelta(minutes=minutes_after_open), event.pk])


# --- the answer ---

def test_the_first_complete_answer_is_stamped_once_and_never_moves():
    case = _case()
    answers.record(case, actor="t1a", reason="our checkout pods", responsibility="internal", fault_domain="software")
    case.refresh_from_db()
    assert case.answered_at is None  # impact still unknown: not an answer yet
    answers.record(case, actor="t1a", reason="a third of checkouts fail", impact="high")
    case.refresh_from_db()
    first = case.answered_at
    assert first
    assert case.answered_by == "t1a"
    [event] = case.history.filter(kind="answered")
    assert event.data["impact"] == "high"
    assert event.data["seconds_to_answer"] >= 30 * 60
    assert "ours, high impact, software" in event.body
    answers.record(case, actor="t2a", reason="actually the CDN", responsibility="vendor")
    case.refresh_from_db()
    assert case.answered_at == first
    assert case.responsibility == "vendor"
    assert grading.first_answer(case)["responsibility"] == "internal"  # the graded answer is the first one


def test_impact_none_is_an_answer_on_its_own():
    case = _case()
    answers.record(case, actor="t1a", reason="checks are clean", impact="none")
    case.refresh_from_db()
    assert case.answered_at
    assert answers.summary(case) == "no impact"


@pytest.mark.parametrize("kwargs, message", [
    ({"reason": "x"}, "at least one"),
    ({"impact": "high", "reason": " "}, "reason"),
    ({"impact": "huge", "reason": "x"}, "impact is one of"),
    ({"responsibility": "theirs", "reason": "x"}, "responsibility is one of"),
    ({"fault_domain": "cosmic", "reason": "x"}, "fault_domain is one of"),
])
def test_bad_answers_are_refused(kwargs, message):
    case = _case()
    with pytest.raises(ValueError, match=message):
        answers.record(case, actor="t1a", **kwargs)


def test_the_form_needs_one_part():
    assert not AnswerForm({"reason": "x"}).is_valid()
    assert AnswerForm({"impact": "low", "reason": "x"}).is_valid()


def test_the_impact_choices_use_the_configured_scale(settings):
    settings.IMPACT_SCALE = {"low": "one region", "moderate": "two regions", "high": "everywhere"}
    labels = dict(AnswerForm().fields["impact"].choices)
    assert labels["high"] == "High: everywhere"


def test_triage_fills_only_empty_parts():
    case = _case()
    answers.record(case, actor="t1a", reason="a supplier", responsibility="vendor")
    case.refresh_from_db()
    answers.from_triage(case, verdict="real", responsibility="internal", fault_domain="environment",
                        actor="system:t1-assistant")
    case.refresh_from_db()
    assert (case.responsibility, case.fault_domain) == ("vendor", "environment")  # the person's part stands
    assert case.answered_at is None
    answers.from_triage(case, verdict="undetermined", responsibility="client", fault_domain="software", actor="x")
    case.refresh_from_db()
    assert case.responsibility == "vendor"


def test_a_false_positive_answers_no_impact_unless_someone_set_impact():
    case = _case()
    answers.from_triage(case, verdict="false_positive", responsibility="internal", fault_domain="software",
                        actor="system:t1-assistant")
    case.refresh_from_db()
    assert case.impact == "none"
    assert case.answered_by == "system:t1-assistant"
    other = _case(impact="low")
    answers.from_triage(other, verdict="false_positive", responsibility="internal", fault_domain="software", actor="x")
    other.refresh_from_db()
    assert other.impact == "low"
    assert other.answered_at is None


def test_setting_impact_on_the_page_can_complete_the_answer():
    t1 = _user("t1", "T1")
    case = _case(responsibility="client", fault_domain="software")
    code, body = operations_api.perform_action(t1, case, "context", {"severity": "P2", "impact": "moderate",
                                                                      "reason": "one client's release"})
    assert code == 200, body
    case.refresh_from_db()
    assert case.answered_at
    assert case.answered_by == "t1"


# --- the three surfaces ---

def test_the_answer_over_the_api_and_mcp():
    t1 = _user("t1", "T1")
    case = _case()
    client = APIClient()
    client.force_authenticate(t1)
    reply = client.post(f"/api/cases/{case.number}/actions/answer/",
                        {"responsibility": "internal", "fault_domain": "environment", "reason": "a full disk"},
                        format="json")
    assert reply.status_code == 200, reply.content
    detail = client.get(f"/api/cases/{case.number}/").json()
    assert (detail["responsibility"], detail["fault_domain"], detail["answered_at"]) == ("internal", "environment", None)
    token = mcp_server._principal.set(t1.pk)
    try:
        done = mcp_server.answer_case(case.number, "a fifth of users", impact="moderate")
        bad = mcp_server.answer_case(case.number, "no parts")
    finally:
        mcp_server._principal.reset(token)
    assert "error" not in done, done
    assert "error" in bad
    case.refresh_from_db()
    assert case.answered_at is not None


def test_the_tool_is_registered():
    names = {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}
    assert "answer_case" in names


# --- time to act ---

def test_time_to_act_counts_from_the_answer():
    case = _case(minutes_ago=60)
    answers.record(case, actor="t1a", reason="r", responsibility="internal", impact="high", fault_domain="software")
    case.refresh_from_db()
    Case.objects.filter(pk=case.pk).update(answered_at=case.created_at + timedelta(minutes=10))
    case.refresh_from_db()
    append(case, "tier_paged", "Paging failed", data={"ok": False})
    _at(case, "tier_paged", 12)
    assert answers.measures(case) == {"seconds_to_answer": 600, "seconds_to_act": None}  # a failed page isn't an act
    append(case, "sme_paged", "Engaged the database team")
    _at(case, "sme_paged", 25)
    assert answers.measures(case)["seconds_to_act"] == 15 * 60


def test_an_act_before_the_answer_counts_as_zero_and_impact_none_needs_none():
    case = _case(minutes_ago=60)
    append(case, "tier_paged", "T1 paged", data={"ok": True})
    _at(case, "tier_paged", 1)
    answers.record(case, actor="t1a", reason="r", responsibility="vendor", impact="low", fault_domain="environment")
    case.refresh_from_db()
    assert answers.measures(case)["seconds_to_act"] == 0
    quiet = _case()
    answers.record(quiet, actor="t1a", reason="clean", impact="none")
    quiet.refresh_from_db()
    append(quiet, "tier_paged", "T1 paged", data={"ok": True})
    assert answers.measures(quiet)["seconds_to_act"] is None
    assert answers.measures(_case()) == {"seconds_to_answer": None, "seconds_to_act": None}


# --- answer quality ---

def _answered_and_closed():
    case = _case(minutes_ago=90)
    answers.record(case, actor="t1a", reason="r", responsibility="internal", impact="low", fault_domain="software")
    Case.objects.filter(pk=case.pk).update(answered_at=case.created_at + timedelta(minutes=20), stage="closed")
    case.refresh_from_db()
    return case


def test_each_part_of_the_answer_is_graded_once_closed():
    t2 = _user("t2", "T2")
    open_case = _case()
    answers.record(open_case, actor="t1a", reason="r", impact="none")
    open_case.refresh_from_db()
    with pytest.raises(ValueError, match="closed or in review"):
        grading.record_grade(open_case, user=t2, subject="answer", subject_id="impact", grade="correct", justification="j")
    case = _answered_and_closed()
    with pytest.raises(ValueError, match="one part"):
        grading.record_grade(case, user=t2, subject="answer", subject_id="severity", grade="correct", justification="j")
    with pytest.raises(ValueError, match="Grade a answer as one of"):
        grading.record_grade(case, user=t2, subject="answer", subject_id="impact", grade="warranted", justification="j")
    grading.record_grade(case, user=t2, subject="answer", subject_id="impact", grade="missed",
                         justification="a third of users were affected")
    grading.record_grade(case, user=t2, subject="answer", subject_id="responsibility", grade="correct", justification="j")
    record = grading.record(case)["answer"]
    assert record["given"] == {"responsibility": "internal", "impact": "low", "fault_domain": "software"}
    assert record["seconds_to_answer"] == 20 * 60
    assert record["grades"]["impact"]["grade"] == "missed"
    assert record["grades"]["fault_domain"] is None
    assert case.history.filter(kind="escalation_graded", body__startswith="Answer's impact graded missed").exists()


def test_a_part_the_answer_left_out_cant_be_graded():
    t2 = _user("t2", "T2")
    case = _case()
    answers.record(case, actor="t1a", reason="clean", impact="none")
    Case.objects.filter(pk=case.pk).update(stage="closed")
    case.refresh_from_db()
    with pytest.raises(ValueError, match="didn't include responsibility"):
        grading.record_grade(case, user=t2, subject="answer", subject_id="responsibility", grade="correct",
                             justification="j")
    unanswered = _case()
    Case.objects.filter(pk=unanswered.pk).update(stage="closed")
    unanswered.refresh_from_db()
    with pytest.raises(ValueError, match="no answer"):
        grading.record_grade(unanswered, user=t2, subject="answer", subject_id="impact", grade="correct",
                             justification="j")
    assert grading.record(unanswered)["answer"] is None


# --- the report ---

def test_the_report_shows_the_three_measures_side_by_side():
    t2 = _user("t2", "T2")
    right, wrong = _answered_and_closed(), _answered_and_closed()
    Case.objects.filter(pk=wrong.pk).update(answered_at=wrong.created_at + timedelta(minutes=40))
    append(right, "communication_sent", "Told the supplier")
    _at(right, "communication_sent", 30)
    _case()  # unanswered
    for case, grade in ((right, "correct"), (wrong, "missed")):
        grading.record_grade(case, user=t2, subject="answer", subject_id="impact", grade=grade, justification="j")
    grading.record_grade(wrong, user=t2, subject="answer", subject_id="responsibility", grade="correct",
                         justification="j")
    report = operations_api.report_json("30")["answers"]
    assert (report["cases"], report["answered"], report["unanswered"]) == (3, 2, 1)
    assert report["median_minutes_to_answer"] == 30.0
    assert report["p90_minutes_to_answer"] >= 30.0
    assert (report["acted"], report["median_minutes_to_act"]) == (1, 10.0)
    quality = report["quality"]
    assert (quality["graded"], quality["right"], quality["right_percent"]) == (2, 1, 50.0)
    assert quality["parts"]["impact"] == {"correct": 1, "missed": 1, "undetermined": 0, "percent": 50.0}
    assert quality["parts"]["fault_domain"]["percent"] is None
    assert set(report["impact_scale"]) == {"low", "moderate", "high"}


def test_an_empty_report_has_no_measures():
    report = operations_api.report_json("30")["answers"]
    assert (report["answered"], report["median_minutes_to_answer"], report["p90_minutes_to_act"]) == (0, None, None)


def test_a_second_writer_doesnt_stamp_the_answer_again():
    case = _case(impact="none")
    stale = Case.objects.get(pk=case.pk)
    assert answers.note_if_answered(case, "t1a") is True
    assert answers.note_if_answered(stale, "t1b") is False  # the row was stamped meanwhile
    assert case.history.filter(kind="answered").count() == 1


def test_long_waits_read_in_hours():
    case = _case(minutes_ago=300, impact="none")
    answers.note_if_answered(case, "t1a")
    assert "Answered in 5.0 h" in case.history.get(kind="answered").body


def test_the_report_skips_a_failed_page():
    case = _answered_and_closed()
    append(case, "tier_paged", "Paging failed", data={"ok": False})
    _at(case, "tier_paged", 25)
    assert operations_api.report_json("30")["answers"]["acted"] == 0
