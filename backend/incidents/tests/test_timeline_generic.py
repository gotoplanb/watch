"""History (ADR-031, ADR-069): a case's history is its append-only CaseEvents with the engine's
Transitions inline; a problem keeps the generic GFK timeline."""
import pytest
from django.contrib.contenttypes.models import ContentType

from incidents import services
from incidents.models import CaseEvent, Problem, Tier
from incidents.tests.factories import make_incident


def _incident():
    return make_incident(source="s", payload={}, title="t", dedupe_key="tl1", current_tier=Tier.T1)


@pytest.mark.django_db
def test_problem_event_attaches_via_gfk():
    problem = Problem.objects.create(title="p")
    ev = services.add_note(problem, actor="u", body="hi")
    assert ev.record == problem                                    # GFK resolves back to the record
    assert ev.content_type == ContentType.objects.get_for_model(Problem)
    assert str(ev.object_id) == str(problem.pk)                    # stored as the UUID string
    assert list(problem.events.all()) == [ev]                      # reverse GenericRelation
    assert [i["kind"] for i in services.timeline(problem)] == ["event"]


@pytest.mark.django_db
def test_case_note_is_a_case_event():
    case = _incident()
    ev = services.add_note(case, actor="u", body="hi")
    assert isinstance(ev, CaseEvent)
    assert (ev.case, ev.kind, ev.type) == (case, "comment", "note")


@pytest.mark.django_db
def test_case_timeline_shows_transitions_inline_once():
    case = _incident()
    services.add_note(case, actor="u", body="note")
    services.escalate(case.id, actor="7")                          # -> a Transition + its history line
    items = services.timeline(case)
    kinds = [i["kind"] for i in items]
    assert kinds.count("transition") == 1
    # The transition's own history line is folded into the Transition, not shown twice.
    assert not [i for i in items if i["kind"] == "event" and i["obj"].kind == "lifecycle_transition"]
    assert case.history.filter(kind="lifecycle_transition").count() == 1
