"""Property-based tests of idempotent intake (F-084, ADR-009, ADR-069 §7).

Two kinds: properties of the dedupe key over any payload Hypothesis can generate, and a stateful
run of deliveries, redeliveries (with fresh volatile fields), source event ids and resolves against
a model of which alerts have an open case. Invariant: never two open cases for one dedupe key; a
delivery while its case is open is that case; a re-fire after resolve opens a new one.
"""
import pytest
from django.conf import settings as django_settings
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule, run_state_machine_as_test

from incidents import intake, services
from incidents.models import OPEN_STAGES, Case

pytestmark = pytest.mark.django_db

VOLATILE = django_settings.INTAKE_VOLATILE_FIELDS
scalars = st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=12))
values = st.recursive(scalars, lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=6), inner, max_size=3),
                      max_leaves=8)
keys = st.text(min_size=1, max_size=10).filter(lambda k: k not in VOLATILE)
payloads = st.dictionaries(keys, values, max_size=6)
noise = st.dictionaries(st.sampled_from(VOLATILE), values, max_size=len(VOLATILE))


@given(payload=payloads, first=noise, second=noise)
def test_volatile_fields_never_change_the_key(payload, first, second):
    """A redelivery differs only in volatile fields, so it hashes like the original (ADR-009)."""
    assert intake.compute_dedupe_key({**payload, **first}, None) == intake.compute_dedupe_key({**payload, **second}, None)


@given(payload=payloads)
def test_key_order_never_changes_the_key(payload):
    reordered = dict(reversed(list(payload.items())))
    assert intake.compute_dedupe_key(payload, None) == intake.compute_dedupe_key(reordered, None)


@given(a=payloads, b=payloads)
def test_different_alerts_get_different_keys(a, b):
    assume(intake.normalize_payload(a) != intake.normalize_payload(b))
    assert intake.compute_dedupe_key(a, None) != intake.compute_dedupe_key(b, None)


@given(payload=payloads, event_id=st.text(min_size=1, max_size=20))
def test_a_source_event_id_wins_over_the_payload(payload, event_id):
    assert intake.compute_dedupe_key(payload, event_id) == f"src:{event_id}"
    assert intake.compute_dedupe_key({}, event_id) == intake.compute_dedupe_key(payload, event_id)


ALERTS = [{"alert": "disk full", "host": "db-1"}, {"alert": "5xx spike", "service": "checkout"},
          {"alert": "latency", "service": "search", "p99": 900}]


class Deliveries(RuleBasedStateMachine):
    """A handful of alerts delivered, redelivered and resolved in any order."""

    def __init__(self):
        super().__init__()
        self.open = {}  # alert index -> pk of its open case
        self.opened = 0
        self.tag = Case.objects.count()  # keys from earlier examples are namespaced away

    def _payload(self, i):
        return {**ALERTS[i], "run": self.tag}

    @rule(i=st.integers(0, len(ALERTS) - 1), extra=noise)
    def deliver(self, i, extra):
        case, created = intake.create_incident_idempotent(source="prop", title=ALERTS[i]["alert"],
                                                          payload={**self._payload(i), **extra})
        if i in self.open:
            assert (case.pk, created) == (self.open[i], False)
        else:
            assert created
            self.open[i], self.opened = case.pk, self.opened + 1

    @rule(i=st.integers(0, len(ALERTS) - 1))
    def resolve(self, i):
        if i in self.open:
            services.resolve(self.open.pop(i), actor="prop")

    @invariant()
    def one_open_case_per_key(self):
        rows = list(Case.objects.filter(source="prop", payload__run=self.tag, stage__in=OPEN_STAGES)
                    .values_list("dedupe_key", flat=True))
        assert len(rows) == len(set(rows)) == len(self.open)

    @invariant()
    def every_case_is_counted(self):
        assert Case.objects.filter(source="prop", payload__run=self.tag).count() == self.opened


def test_deliveries():
    run_state_machine_as_test(Deliveries, settings=settings(
        max_examples=40, stateful_step_count=20, deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture]))
