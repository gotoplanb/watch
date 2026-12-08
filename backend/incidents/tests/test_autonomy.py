"""The triage assistant earns autonomy from its grades and loses it faster (ADR-076): per matrix entry,
AI decisions only, per model and prompt; widening proposed, narrowing applied at once and cleared by T3."""
import pytest
from django.contrib.auth.models import Group, User
from rest_framework.test import APIClient

from incidents import autonomy, grading, mcp_server, routing_matrix, triage_eval
from incidents.models import AutonomyOverride, CaseEvent, EscalationGrade, TriageDecision
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db
PROMPT = "a" * 64


def _user(name, tier):
    user = User.objects.create_user(name)
    user.groups.add(Group.objects.get_or_create(name=tier)[0])
    return user


def _decision(case, verdict="false_positive", disposition="no_action", mode="race", provider="conduct",
              model="gemma4:e4b", cell=("internal", "environment")):
    return TriageDecision.objects.create(case=case, actor=TriageDecision.ASSISTANT_ACTOR, responsibility=cell[0],
                                         fault_domain=cell[1], verdict=verdict, disposition=disposition, mode=mode,
                                         provider=provider, model=model, prompt_sha256=PROMPT)


def _graded(n, grade="correct", **kw):
    case = make_incident(title="graded")
    grader = User.objects.get_or_create(username="grader")[0]
    for _ in range(n):
        d = _decision(case, **kw)
        EscalationGrade.objects.create(case=case, subject="triage", triage=d, grade=grade, justification="x",
                                       graded_by=grader)
    return case


@pytest.fixture
def baseline(monkeypatch):
    monkeypatch.setattr(triage_eval, "load_baseline", lambda: {"model": "gemma4:e4b", "prompt_sha256": PROMPT})


def test_the_matrix_names_entries_and_the_actions_a_verdict_has():
    assert routing_matrix.entry_key("internal", "software", "real") == "internal/software"
    assert routing_matrix.entry_key("internal", "software", "false_positive") == "*"
    assert routing_matrix.actions_for("false_positive") == {"auto_resolve", "no_action"}
    assert routing_matrix.actions_for("undetermined") == {"no_action"}


def test_a_strong_record_proposes_widening_never_applies_it(baseline):
    _graded(20)  # false_positive · * · race: the matrix says no_action there
    status = autonomy.status()
    (row,) = status["cells"]
    assert (row["verdict"], row["cell"], row["mode"], row["graded"], row["accuracy"]) == ("false_positive", "*", "race", 20, 1.0)
    (proposal,) = status["proposals"]
    assert (proposal["kind"], proposal["to"]) == ("widen", ["auto_resolve"])
    assert routing_matrix.dispose("internal", "environment", "false_positive", "race") == "no_action"


@pytest.mark.parametrize("change", ["too_few", "below_bar", "no_baseline", "undetermined_only"])
def test_no_widening_without_the_full_bar(change, monkeypatch):
    monkeypatch.setattr(triage_eval, "load_baseline",
                        lambda: None if change == "no_baseline" else {"model": "gemma4:e4b", "prompt_sha256": PROMPT})
    if change == "too_few":
        _graded(19)
    elif change == "below_bar":
        _graded(19)
        _graded(2, grade="missed")
    elif change == "undetermined_only":
        _graded(25, grade="undetermined")
    else:
        _graded(20)
    assert autonomy.status()["proposals"] == []


def test_matrix_decisions_and_other_fingerprints_dont_mix(baseline):
    _graded(20, provider="matrix")
    assert autonomy.status()["cells"] == []
    _graded(10, model="gemma4:e4b")
    _graded(10, model="claude-sonnet-5-5")
    assert sorted(r["graded"] for r in autonomy.status()["cells"]) == [10, 10]
    assert autonomy.status()["proposals"] == []


def test_a_verdict_with_no_action_anywhere_proposes_nothing(baseline):
    _graded(20, verdict="undetermined", mode="highway")
    assert autonomy.status()["proposals"] == []


def _resolved(t2):
    from incidents import services
    case = make_incident(title="auto-resolved")
    services.resolve(case.id, actor=str(t2.pk), reason="done")
    case.refresh_from_db()
    return case


def test_a_costly_miss_narrows_at_once_and_t3_clears_it(settings):
    settings.ESCALATION_LOCAL_MODE = True
    t2, t3 = _user("t2", "T2"), _user("t3", "T3")
    case = _resolved(t2)
    acted = _decision(case, disposition="auto_resolve", mode="highway")
    grading.record_grade(case, user=t2, subject="triage", subject_id=str(acted.id), grade="missed",
                         justification="it was a real outage")
    override = autonomy.active_override("false_positive", "*", "highway")
    assert override is not None
    assert override.matrix_action == "auto_resolve"
    assert "Costly miss" in override.reason
    assert CaseEvent.objects.filter(case=case, kind="autonomy_narrowed").exists()
    status = autonomy.status()
    assert status["cells"][0]["effective_action"] == "no_action"
    assert [p["kind"] for p in status["proposals"]] == ["narrow"]

    # a second miss doesn't stack a second override
    again = _decision(case, disposition="auto_resolve", mode="highway")
    grading.record_grade(case, user=t2, subject="triage", subject_id=str(again.id), grade="missed", justification="y")
    assert AutonomyOverride.objects.count() == 1

    with pytest.raises(PermissionError):
        autonomy.clear(t2, override.id, "fixed")
    with pytest.raises(ValueError):
        autonomy.clear(t3, override.id, " ")
    autonomy.clear(t3, override.id, "prompt fixed")
    assert autonomy.active_override("false_positive", "*", "highway") is None
    with pytest.raises(ValueError):
        autonomy.clear(t3, override.id, "again")


def test_misses_that_dont_narrow(settings):
    settings.ESCALATION_LOCAL_MODE = True
    t2 = _user("t2", "T2")
    case = _resolved(t2)
    # the assistant took no action: a miss there costs nothing, and race's FP entry acts on nothing
    quiet = _decision(case, disposition="no_action", mode="race")
    grading.record_grade(case, user=t2, subject="triage", subject_id=str(quiet.id), grade="missed", justification="x")
    # an acting entry, but the miss wasn't the assistant's action (graded correct)
    fine = _decision(case, disposition="auto_resolve", mode="highway")
    grading.record_grade(case, user=t2, subject="triage", subject_id=str(fine.id), grade="correct", justification="x")
    # a person's triage decision never narrows the assistant
    person = TriageDecision.objects.create(case=case, actor=str(t2.pk), responsibility="internal",
                                           fault_domain="software", verdict="false_positive",
                                           disposition="auto_resolve", mode="highway")
    grading.record_grade(case, user=t2, subject="triage", subject_id=str(person.id), grade="missed", justification="x")
    assert not AutonomyOverride.objects.exists()


def test_a_slip_below_the_bar_narrows_an_acting_entry(settings):
    settings.ESCALATION_LOCAL_MODE = True
    t2 = _user("t2", "T2")
    _graded(18, mode="highway")
    _graded(1, grade="missed", mode="highway")  # an earlier miss that didn't act (disposition no_action)
    case = _resolved(t2)
    last = _decision(case, mode="highway")  # no_action disposition, so only the slip can narrow
    grading.record_grade(case, user=t2, subject="triage", subject_id=str(last.id), grade="missed", justification="z")
    override = autonomy.active_override("false_positive", "*", "highway")
    assert override is not None
    assert "Slipped below 95%" in override.reason


def test_triage_disposes_no_action_under_an_override(settings, monkeypatch):
    from incidents import triage, triage_ai
    from incidents.models import SessionCheck
    settings.ESCALATION_LOCAL_MODE = True
    AutonomyOverride.objects.create(verdict="false_positive", cell="*", mode="highway", matrix_action="auto_resolve",
                                    reason="test")
    case = make_incident(title="check")
    check = SessionCheck.objects.create(subject_kind="session", subject_hash="s1", verdict="errors_found:1")
    check.error_spans.create(trace_id="t", span_id="s", name="GET /teapot", service="x", http_status=418)
    monkeypatch.setattr(triage_ai, "classify", lambda text: triage_ai.TriageResult(
        responsibility="internal", fault_domain="environment", verdict="false_positive", confidence=0.9,
        rationale="r", provider="conduct", model="m"))
    decision = triage.run_triage(case, check)
    assert decision.disposition == "no_action"
    assert decision.prompt_sha256 == triage.triage_eval_prompt_sha()
    case.refresh_from_db()
    assert case.resolved_at is None
    assert CaseEvent.objects.filter(case=case, body__contains="narrowed by an autonomy override").exists()


def test_api_mcp_and_permissions(settings):
    t2, t3 = _user("t2", "T2"), _user("t3", "T3")
    override = AutonomyOverride.objects.create(verdict="false_positive", cell="*", mode="highway",
                                               matrix_action="auto_resolve", reason="test")
    api = APIClient()
    api.force_authenticate(t2)
    body = api.get("/api/triage/autonomy/").json()
    assert body["overrides"][0]["id"] == str(override.id)
    url = f"/api/triage/autonomy/overrides/{override.id}/clear/"
    assert api.post(url, {"reason": "fixed"}, format="json").status_code == 403
    api.force_authenticate(t3)
    assert api.post(url, {"reason": "fixed"}, format="json").json()["overrides"] == []

    mcp_server._principal.set(t3.pk)
    assert "error" in mcp_server.clear_autonomy_override(str(override.id), "again")
    assert "proposals" in mcp_server.get_triage_autonomy()


def test_the_reports_page_shows_triage_autonomy(client):
    user = _user("t2", "T2")
    client.force_login(user)
    page = client.get("/ui/reports/")
    assert page.status_code == 200
    assert b"Triage autonomy" in page.content
