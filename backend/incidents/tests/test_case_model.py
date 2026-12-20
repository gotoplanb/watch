"""One case, four stages (ADR-069): review marking, resolve routing, the shared incident action,
and the case API and page that front them."""
import pytest
from django.contrib.auth.models import Group, User
from django.test import Client
from rest_framework.test import APIClient

from incidents import assessments, services
from incidents.models import Case, CaseStage, Status, Tier
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db


def _user(name, tier=None):
    user = User.objects.create_user(name)
    if tier:
        user.groups.add(Group.objects.get_or_create(name=tier)[0])
    return user


def test_resolve_closes_unless_marked_for_review(settings):
    settings.ESCALATION_LOCAL_MODE = True
    plain, marked = make_incident(), make_incident()
    services.set_review(marked.pk, user=_user("t2", "T2"), needed=True, reason="customer-visible")
    services.resolve(plain.pk, actor="1")
    services.resolve(marked.pk, actor="1")
    plain.refresh_from_db()
    marked.refresh_from_db()
    assert (plain.stage, plain.outcome, plain.engine_status) == (CaseStage.CLOSED, "resolved", Status.RESOLVED)
    assert plain.closed_at is not None
    assert (marked.stage, marked.closed_at) == (CaseStage.REVIEW, None)
    assert marked.history.filter(kind="review_marked", body="customer-visible").exists()
    # Resolving again is a no-op once the incident stage is over.
    assert services.resolve(plain.pk, actor="1").stage == CaseStage.CLOSED


def test_reaching_t3_marks_review_and_only_t3_clears_it(settings):
    settings.ESCALATION_LOCAL_MODE = True
    case = make_incident(current_tier=Tier.T2)
    services.escalate(case.pk, actor="1")
    case.refresh_from_db()
    assert (case.current_tier, case.needs_review, case.review_marked_by_t3_escalation) == ("T3", True, True)
    t2 = _user("t2", "T2")
    with pytest.raises(PermissionError, match="only T3"):
        services.set_review(case.pk, user=t2, needed=False)
    case = services.set_review(case.pk, user=_user("t3", "T3"), needed=False, reason="minor after all")
    assert (case.needs_review, case.review_marked_by_t3_escalation) == (False, False)
    assert case.history.filter(kind="review_cleared").exists()


def test_review_marking_needs_t2_and_a_closed_case_can_be_sent_to_review():
    case = make_incident(status=Status.RESOLVED)
    t1, t3 = _user("t1", "T1"), _user("t3", "T3")
    with pytest.raises(PermissionError, match="needs T2 or T3"):
        services.set_review(case.pk, user=t1, needed=True)
    case = services.set_review(case.pk, user=_user("t2", "T2"), needed=True)
    assert (case.stage, case.closed_at) == (CaseStage.REVIEW, None)
    with pytest.raises(ValueError, match="already in review"):
        services.set_review(case.pk, user=t3, needed=False)


def test_act_refuses_anything_but_an_open_incident_at_the_expected_tier(settings):
    settings.ESCALATION_LOCAL_MODE = True
    case = make_incident()
    with pytest.raises(services.ActionError, match="is at T1, not T2"):
        services.act(case, "ack", actor="1", expected_tier="T2")
    with pytest.raises(services.ActionError) as bad:
        services.act(case, "reopen", actor="1")
    assert bad.value.status == 400
    assert services.act(case, "ack", actor="1").acknowledged_at is not None
    assert services.act(case, "escalate", actor="1").current_tier == "T2"
    with pytest.raises(services.ActionError, match="moved on before your resolve landed"):
        services.act(case, "resolve", actor="1")  # a view from T1; the case is at T2 (F-084)
    closed = services.act(Case.objects.get(pk=case.pk), "resolve", actor="1")
    with pytest.raises(services.ActionError, match="not an open incident"):
        services.act(closed, "ack", actor="1")


def test_act_in_the_real_engine_only_sends_the_outcome(settings, monkeypatch):
    from incidents import escalation
    settings.ESCALATION_LOCAL_MODE = False
    sent = []
    monkeypatch.setattr(escalation, "send_outcome", lambda case, outcome, **kw: sent.append(outcome) or True)
    case = make_incident()
    assert services.act(case, "escalate", actor="1").current_tier == "T1"  # the commit Lambda moves it
    assert sent == [escalation.OUTCOME_ESCALATE]


def test_a_refused_token_is_a_409_in_the_real_engine(settings, monkeypatch):
    """The case moved on before the action landed (consumed, timed out, between tiers): say so (F-084)."""
    from incidents import escalation
    settings.ESCALATION_LOCAL_MODE = False
    monkeypatch.setattr(escalation, "send_outcome", lambda *a, **k: False)
    monkeypatch.setattr(escalation, "execution_ended", lambda case: False)
    case = make_incident(current_tier="T2")
    with pytest.raises(services.ActionError, match="moved on before your resolve landed"):
        services.act(case, "resolve", actor="1")
    with pytest.raises(services.ActionError, match="moved on before your escalate landed"):
        services.act(case, "escalate", actor="1")


def test_the_api_resolves_a_case_whose_execution_ended(settings, monkeypatch):
    """EscalationExhausted after T3: no task will take the token, so the API resolves it (ADR-077)."""
    from incidents import escalation
    settings.ESCALATION_LOCAL_MODE = False
    monkeypatch.setattr(escalation, "send_outcome", lambda *a, **k: False)
    monkeypatch.setattr(escalation, "execution_ended", lambda case: True)
    case = make_incident(current_tier="T3", current_task_token="dead", escalation_execution_arn="arn:x")
    done = services.act(case, "resolve", actor="1", reason="fixed")
    assert done.stage in (CaseStage.CLOSED, CaseStage.REVIEW)
    assert done.current_task_token == ""
    assert done.history.filter(body__contains="execution had already ended").exists()
    # only a resolve takes this path: an escalate at T3 on an ended execution changes nothing
    other = make_incident(current_tier="T3", escalation_execution_arn="arn:y")
    assert services.act(other, "escalate", actor="1").stage == CaseStage.INCIDENT


def test_case_api_actions_and_review(settings):
    settings.ESCALATION_LOCAL_MODE = True
    case = make_incident()
    api = APIClient()
    api.force_authenticate(_user("t1", "T1"))
    assert api.post(f"/api/cases/{case.number}/review/", {"needed": True}, format="json").status_code == 403
    assert api.post(f"/api/cases/{case.number}/ack/", {"expected_tier": "T2"}, format="json").status_code == 409
    assert api.post(f"/api/cases/{case.number}/ack/", {}, format="json").json()["acknowledged_at"]
    escalated = api.post(f"/api/cases/{case.number}/escalate/", {"reason": "need T2"}, format="json").json()
    assert escalated["current_tier"] == "T2"
    assert api.post(f"/api/cases/{case.number}/resolve/", {}, format="json").status_code == 403  # now T2's
    t2 = APIClient()
    t2.force_authenticate(_user("t2", "T2"))
    marked = t2.post(f"/api/cases/{case.number}/review/", {"needed": True, "reason": "x"}, format="json").json()
    assert marked["needs_review"] is True
    resolved = t2.post(f"/api/cases/{case.number}/resolve/", {"reason": "fixed"}, format="json").json()
    assert (resolved["stage"], resolved["outcome"]) == ("review", "resolved")
    assert t2.post(f"/api/cases/{case.number}/review/", {"needed": False}, format="json").status_code == 409
    assert t2.post(f"/api/cases/{case.number}/ack/", {}, format="json").status_code == 409
    listed = t2.get("/api/cases/?stage=review").json()
    assert [row["number"] for row in listed] == [case.number]
    assert [row["number"] for row in t2.get("/api/cases/?outcome=resolved").json()] == [case.number]
    other = make_incident()
    assert [row["number"] for row in t2.get("/api/cases/?stage=open").json()] == [other.number]


def test_ui_case_link_opens_the_right_page():
    client = Client()
    client.force_login(_user("viewer"))
    direct = make_incident()
    assessed, _ = assessments.receive(title="Concern", source="monitor", signal="errors up")
    assert client.get(f"/ui/cases/{direct.pk}/")["Location"] == f"/ui/assessments/{direct.pk}/"  # one page (#75)
    assert client.get(f"/ui/cases/{assessed.pk}/")["Location"] == f"/ui/assessments/{assessed.pk}/"


def test_no_handoff_brief_until_one_is_started():
    case = make_incident()
    assert services.latest_handoff(case) is None
    assert str(case).startswith(f"{case.number} [incident/T1]")
