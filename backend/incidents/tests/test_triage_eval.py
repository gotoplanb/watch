"""The triage eval gate (watch#88, ADR-075): the case set stays valid, the baseline stays current with
the prompt and the cases, and the scoring and gate behave. No model calls: the stub stands in."""
import pytest

from incidents import triage_ai, triage_eval
from incidents.models import FaultDomain, Responsibility, TriageVerdict

CASES = triage_eval.load_cases()


def test_the_set_is_24_cases_with_unique_ids_and_valid_labels():
    assert len(CASES) == 24
    assert len({c["id"] for c in CASES}) == 24
    valid = {"responsibility": Responsibility.values, "fault_domain": FaultDomain.values,
             "verdict": TriageVerdict.values}
    for case in CASES:
        assert case["expect"]["verdict"] is not None, case["id"]
        for field, want in case["expect"].items():
            assert want is None or want in valid[field], (case["id"], field, want)


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_every_case_is_left_to_the_ai_fallback(case):
    """A case the matrix classifies never reaches the model, so it would measure nothing."""
    assert triage_eval.matched_by_matrix(case) is None


def test_every_verdict_is_covered():
    assert {c["expect"]["verdict"] for c in CASES} == set(TriageVerdict.values)


def test_the_baseline_matches_the_current_prompt_and_cases():
    """Edit the triage prompt or the case set and this fails until the eval is rerun
    (`make eval-triage UPDATE_BASELINE=1`, with Conduct up) and the new baseline committed."""
    baseline = triage_eval.load_baseline()
    assert baseline, "No triage eval baseline: run `make eval-triage UPDATE_BASELINE=1`."
    assert baseline["prompt_sha256"] == triage_eval.fingerprint()["prompt_sha256"], \
        "triage_ai.SYSTEM_PROMPT changed: rerun `make eval-triage`, then UPDATE_BASELINE=1 if it passes."
    assert baseline["cases_sha256"] == triage_eval.fingerprint()["cases_sha256"], \
        "evals/triage_cases.yaml changed: rerun `make eval-triage UPDATE_BASELINE=1`."


def test_evidence_is_rendered_the_way_triage_renders_it():
    text = triage_eval.evidence(CASES[0])
    assert text.startswith("# Triage evidence for EVAL-r01-not-implemented")
    assert "## Error spans" in text
    assert "POST /api/v2/exports (service: checkout-api, ERROR, HTTP 501" in text


def _result(**kw):
    base = {"responsibility": "internal", "fault_domain": "software", "verdict": "real", "confidence": 0.9,
            "rationale": "", "provider": "conduct", "model": "m"}
    return triage_ai.TriageResult(**{**base, **kw})


def test_score_ignores_null_fields():
    real = {"expect": {"responsibility": "internal", "fault_domain": "software", "verdict": "real"}}
    noise = {"expect": {"responsibility": None, "fault_domain": None, "verdict": "false_positive"}}
    assert triage_eval.score(real, _result())
    assert not triage_eval.score(real, _result(fault_domain="environment"))
    assert triage_eval.score(noise, _result(verdict="false_positive", responsibility="client"))


def test_summarize_counts_matches_breaks_and_per_field():
    real = {"id": "a", "expect": {"responsibility": "internal", "fault_domain": "software", "verdict": "real"}}
    noise = {"id": "b", "expect": {"responsibility": None, "fault_domain": None, "verdict": "undetermined"}}
    good = {"responsibility": "internal", "fault_domain": "software", "verdict": "real"}
    report = triage_eval.summarize([
        {"case": real, "ok": True, "broke": False, "got": good},
        {"case": real, "ok": False, "broke": False, "got": {**good, "fault_domain": "environment"}},
        {"case": noise, "ok": False, "broke": True, "got": None},
        {"case": noise, "ok": True, "broke": False, "got": {**good, "verdict": "undetermined"}},
    ])
    assert report["runs"] == 4
    assert report["full_match"] == 0.5
    assert report["contract_breaks"] == 1
    assert report["per_field"] == {"responsibility": 1.0, "fault_domain": 0.5, "verdict": 0.75}
    assert report["per_verdict"] == {"real": 0.5, "undetermined": 0.5}
    assert report["misses"] == ["a", "b"]
    assert report["verdict_confusion"] == {"real -> real": 2, "undetermined -> broken": 1,
                                           "undetermined -> undetermined": 1}
    assert triage_eval.summarize([])["full_match"] == 0.0


BASE = {"provider": "conduct", "model": "gemma4:e4b", "full_match": 0.80, "contract_breaks": 1}


@pytest.mark.parametrize("report, failing", [
    ({**BASE, "full_match": 0.76}, False),           # within the margin
    ({**BASE, "full_match": 0.75}, False),           # exactly at the floor
    ({**BASE, "full_match": 0.74}, True),            # below it
    ({**BASE, "contract_breaks": 3}, False),         # baseline + 2 is chance
    ({**BASE, "contract_breaks": 4}, True),          # beyond the tolerance
    ({**BASE, "model": "qwen3.5:9b"}, True),         # a new model needs its own baseline
])
def test_the_gate(report, failing):
    assert bool(triage_eval.gate(report, BASE)) is failing


def test_no_baseline_fails_the_gate():
    assert "No baseline" in triage_eval.gate(BASE, None)[0]


def test_run_scores_every_case_and_records_breaks(settings, monkeypatch):
    settings.TRIAGE_AI_PROVIDER = "stub"
    seen = []
    report = triage_eval.run(runs=1, progress=seen.append)
    assert report["runs"] == len(seen) == 24
    assert (report["provider"], report["model"]) == ("stub", "local-stub")
    assert report["prompt_sha256"] == triage_eval.sha256(triage_ai.SYSTEM_PROMPT)

    monkeypatch.setattr(triage_ai, "classify", lambda text: (_ for _ in ()).throw(triage_ai.TriageError("x")))
    broken = triage_eval.run(runs=1, cases=CASES[:2])
    assert (broken["contract_breaks"], broken["full_match"], broken["model"]) == (2, 0.0, "unknown")


def test_baseline_round_trips(tmp_path, monkeypatch):
    monkeypatch.setattr(triage_eval, "baseline_path", lambda: tmp_path / "b.json")
    assert triage_eval.load_baseline() is None
    triage_eval.save_baseline(BASE)
    assert triage_eval.load_baseline() == BASE


def test_run_stops_when_the_provider_never_answers(settings, monkeypatch):
    def refuse(text):
        raise triage_ai.ProviderUnavailable("Conduct HTTP 400: model disallowed")
    monkeypatch.setattr(triage_ai, "classify", refuse)
    with pytest.raises(triage_ai.ProviderUnavailable):
        triage_eval.run(runs=1, cases=CASES[:2])
