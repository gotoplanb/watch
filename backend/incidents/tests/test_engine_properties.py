"""Property-based tests of the escalation lifecycle (F-084, ADR-001/007/069/080).

Hypothesis drives one case with random sequences of what happens at the incident stage: people
looking, acking, escalating and resolving from views that may be out of date (two people on one case,
a double-click, a page left open), SLA timeouts, review marks, and the engine redelivering a commit
it already made. Every person's step goes through a randomly chosen interface, the REST API, MCP or
the `wt` CLI, because in real use all three act on the same cases at once from different clients
(ADR-080). After every step the real case is checked against a small reference model of what ADR-007
says should be true, and the invariants that must hold whatever the order. When a sequence breaks one,
Hypothesis shrinks it to the shortest one that still does, naming the interfaces involved.

The model's rule is "act on what you saw" (ADR-077): an action that carries the tier its caller saw
(`expected_tier`, `--expect`) applies only if the case is still at that tier; one that doesn't acts on
the case as it is now.
"""
from datetime import timedelta

import pytest
from django.contrib.auth.models import Group, User
from django.utils import timezone
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, consumes, invariant, rule

from incidents import assessments, cadence, services
from incidents.models import Case, CaseStage, Status, Transition
from incidents.tests.factories import make_incident
from incidents.tests.surfaces_harness import SURFACES, Surfaces

pytestmark = pytest.mark.django_db

TIERS = ["T1", "T2", "T3"]
SYSTEM = Transition.SYSTEM_ACTOR


def _user(name, tier):
    user = User.objects.get_or_create(username=name)[0]
    user.groups.add(Group.objects.get_or_create(name=tier)[0])
    return user


class EscalationLifecycle(RuleBasedStateMachine):
    """One case's incident stage, from T1 at promotion to resolved."""

    views = Bundle("views")

    def __init__(self):
        super().__init__()
        self.t1, self.t2, self.t3 = _user("prop-t1", "T1"), _user("prop-t2", "T2"), _user("prop-t3", "T3")
        self.surfaces = Surfaces()
        case = make_incident(title="property")
        assessments.start_engine(case.pk)  # local:execution:…, as promotion does
        services.record_tier_token(case.pk, "T1", f"local:{case.pk}:T1")  # the record_token Lambda
        self.pk, self.number = case.pk, case.number
        # the reference model
        self.stage, self.tier, self.acked, self.needs_review = CaseStage.INCIDENT, "T1", False, False

    def _case(self):
        return Case.objects.get(pk=self.pk)

    def _escalated(self):
        self.tier, self.acked = TIERS[TIERS.index(self.tier) + 1], False
        self.needs_review = self.needs_review or self.tier == "T3"

    def _resolved(self):
        self.stage = CaseStage.REVIEW if self.needs_review else CaseStage.CLOSED

    def teardown(self):
        self.surfaces.close()

    def _saw(self, view, expect) -> bool:
        """Whether an action from `view` still applies: it carries the tier seen, or acts on now."""
        return not expect or view["tier"] == self.tier

    @rule(target=views, via=st.sampled_from(SURFACES))
    def look(self, via):
        """Someone loads the case through an interface; they may act on it after it has gone stale."""
        return self.surfaces.look(via, self.t3, self.number)

    @rule(view=views, expect=st.booleans(), via=st.sampled_from(SURFACES))
    def ack(self, view, expect, via):
        self.surfaces.act(via, self.t3, self.number, "ack", view["tier"] if expect else None)
        if self.stage == CaseStage.INCIDENT and self._saw(view, expect):
            self.acked = True

    @rule(view=consumes(views), expect=st.booleans(), via=st.sampled_from(SURFACES))
    def escalate(self, view, expect, via):
        """Escalate from a view, through any interface, with or without the tier seen."""
        accepts = self.stage == CaseStage.INCIDENT and self._saw(view, expect)
        accepted = self.surfaces.act(via, self.t3, self.number, "escalate", view["tier"] if expect else None)
        assert accepted == accepts, f"{via} escalate from {view} (expect={expect}) at {self.tier}"
        if accepts and self.tier != "T3":  # at T3 it's accepted and changes nothing: there's no T4
            self._escalated()

    @rule(view=consumes(views), expect=st.booleans(), via=st.sampled_from(SURFACES))
    def resolve(self, view, expect, via):
        applies = self.stage == CaseStage.INCIDENT and self._saw(view, expect)
        accepted = self.surfaces.act(via, self.t3, self.number, "resolve", view["tier"] if expect else None)
        assert accepted == applies, f"{via} resolve from {view} (expect={expect}) at {self.tier}"
        if applies:
            self._resolved()

    @rule()
    def sla_timeout(self):
        """The tier's SLA expires (the local engine's tick; ASL's States.Timeout in the cloud)."""
        Case.objects.filter(pk=self.pk, sla_deadline_at__isnull=False).update(
            sla_deadline_at=timezone.now() - timedelta(seconds=1))
        now = timezone.now()
        cadence._expire_local_tier(self.pk, now)
        if self.stage == CaseStage.INCIDENT and self.tier != "T3":
            self._escalated()

    @rule(tier=st.sampled_from(TIERS[:2]))
    def engine_redelivers_escalate(self, tier):
        """The engine retries a tier's escalate commit it may already have made (a Lambda retry)."""
        applies = self.stage == CaseStage.INCIDENT and self.tier == tier
        services.escalate(self.pk, actor=SYSTEM, from_tier=tier)
        if applies:
            self._escalated()

    @rule(tier=st.sampled_from(TIERS))
    def late_record_token(self, tier):
        """A record_token Lambda for some tier finishes late or runs twice (a cold start, a retry).
        Only tiers up to the case's: a tier's record follows its escalate commit (the TLA+ model,
        escalation/spec, checks that ordering)."""
        if TIERS.index(tier) > TIERS.index(self.tier):
            return
        services.record_tier_token(self.pk, tier, f"local:{self.pk}:{tier}")
        # it only ever re-records the tier the case is at; an earlier tier's record changes nothing

    @rule()
    def mark_review(self):
        services.set_review(self.pk, user=self.t2, needed=True)
        self.needs_review = True
        if self.stage == CaseStage.CLOSED:
            self.stage = CaseStage.REVIEW

    @invariant()
    def matches_the_model(self):
        case = self._case()
        assert (case.stage, case.current_tier) == (self.stage, self.tier)
        assert case.needs_review == self.needs_review
        if self.stage == CaseStage.INCIDENT:
            assert (case.acknowledged_at is not None) == self.acked

    @invariant()
    def one_token_for_the_current_tier_and_none_after(self):
        case = self._case()
        want = f"local:{case.pk}:{case.current_tier}" if case.stage == CaseStage.INCIDENT else ""
        assert case.current_task_token == want

    @invariant()
    def every_tier_entered_once_in_order(self):
        moves = [(t.from_tier, t.to_tier) for t in Transition.objects.filter(case_id=self.pk).order_by("pk")
                 if t.from_tier != t.to_tier]
        assert moves == list(zip(TIERS, TIERS[1:]))[: TIERS.index(self.tier)]

    @invariant()
    def resolved_at_most_once(self):
        assert Transition.objects.filter(case_id=self.pk, to_status=Status.RESOLVED).count() == (
            0 if self.stage == CaseStage.INCIDENT else 1)


EscalationLifecycle.TestCase.settings = settings(
    max_examples=60, stateful_step_count=15, deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])


def test_escalation_lifecycle():
    from hypothesis.stateful import run_state_machine_as_test
    run_state_machine_as_test(EscalationLifecycle, settings=EscalationLifecycle.TestCase.settings)
