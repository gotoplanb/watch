"""Property-based tests of triage autonomy (F-084, ADR-076).

Hypothesis generates grade histories (AI and human decisions, acting and quiet dispositions, both
modes, regrades of earlier decisions) and replays them through `autonomy.on_grade`, as
`grading.record_grade` does. Whatever the history: never two active overrides for one entry; every
costly miss leaves its entry narrowed; nothing narrows without a costly miss or a slip; a widening
is only proposed on the full bar; a person's decisions never move the assistant's autonomy.
"""
from django.contrib.auth.models import User
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.extra.django import TestCase

from incidents import autonomy, triage_eval
from incidents.models import AutonomyOverride, EscalationGrade, TriageDecision
from incidents.tests.factories import make_incident

PROMPT = "b" * 64

decisions = st.fixed_dictionaries({
    "ai": st.booleans(),
    "mode": st.sampled_from(["highway", "race"]),
    "disposition": st.sampled_from(["no_action", "auto_resolve"]),
    "grade": st.sampled_from(["correct", "correct", "correct", "missed", "undetermined"]),
    "regrade": st.one_of(st.none(), st.integers(0, 40)),  # grade an earlier decision again instead
})


def _replay(history):
    case = make_incident(title="autonomy property")
    grader = User.objects.get_or_create(username="prop-grader")[0]
    made, costly = [], set()
    for step in history:
        if step["regrade"] is not None and made:
            decision = made[step["regrade"] % len(made)]
        else:
            decision = TriageDecision.objects.create(
                case=case, actor=TriageDecision.ASSISTANT_ACTOR if step["ai"] else str(grader.pk),
                responsibility="internal", fault_domain="environment", verdict="false_positive",
                disposition=step["disposition"], mode=step["mode"],
                provider="conduct" if step["ai"] else "", model="gemma4:e4b", prompt_sha256=PROMPT)
            made.append(decision)
        grade = EscalationGrade.objects.create(case=case, subject="triage", triage=decision, grade=step["grade"],
                                               justification="p", graded_by=grader)
        autonomy.on_grade(grade)
        if autonomy.is_ai(decision) and step["grade"] == "missed" and decision.disposition != "no_action":
            costly.add(autonomy.entry(decision))
    return costly


class AutonomyProperties(TestCase):

    def setUp(self):
        self._baseline = triage_eval.load_baseline
        triage_eval.load_baseline = lambda: {"model": "gemma4:e4b", "prompt_sha256": PROMPT}

    def tearDown(self):
        triage_eval.load_baseline = self._baseline

    @settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(history=st.lists(decisions, min_size=1, max_size=45))
    def test_any_grade_history(self, history):
        costly = _replay(history)
        active = list(AutonomyOverride.objects.filter(cleared_at__isnull=True))
        entries = [(o.verdict, o.cell, o.mode) for o in active]
        assert len(entries) == len(set(entries)), "two active overrides on one entry"

        # The matrix acts on false positives only in highway; a costly miss there narrows it.
        for entry in costly:
            if autonomy._matrix_action(*entry) != "no_action":
                assert entry in entries, f"costly miss on {entry} left it acting"
        for override in active:
            assert override.matrix_action != "no_action"
            if (override.verdict, override.cell, override.mode) not in costly:
                assert override.reason.startswith("Slipped below")

        status = autonomy.status()
        for proposal in status["proposals"]:
            if proposal["kind"] != "widen":
                continue
            row = next(r for r in status["cells"] if (r["verdict"], r["cell"], r["mode"], r["model"]) ==
                       (proposal["verdict"], proposal["cell"], proposal["mode"], proposal["model"]))
            assert row["graded"] >= autonomy.MIN_GRADED
            assert row["accuracy"] >= autonomy.BAR
            assert row["costly_misses"] == 0
            assert row["effective_action"] == "no_action"

    @settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(history=st.lists(decisions.map(lambda d: {**d, "ai": False, "regrade": None}), min_size=1, max_size=30))
    def test_a_persons_decisions_never_move_autonomy(self, history):
        _replay(history)
        assert not AutonomyOverride.objects.exists()
        assert autonomy.status()["cells"] == []
