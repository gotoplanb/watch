"""
The triage fallback's eval gate (watch#88, ADR-075).

The routing matrix (ADR-037) is deterministic and unit-tested; the AI fallback is what drifts when
its prompt or model changes. This runs a checked-in set of synthetic incidents
(`evals/triage_cases.yaml`, all unmatched by the matrix) through `triage_ai.classify`, renders the
evidence with the same renderer triage uses, scores each reply against its expected
classification, and compares the result with a stored baseline (`evals/triage_baseline.json`).

Scoring: a run of a case is a full match when every expected field that isn't null equals the
reply's. A reply that breaks the JSON contract (TriageError) is a contract break, never a match.
Gate (ADR-075): fail when full-match accuracy falls more than MARGIN below the baseline, or when
contract breaks exceed the baseline's by more than BREAK_TOLERANCE. A different provider or model has no baseline to compare
with, so it fails until a baseline is recorded for it on purpose.

`run()` makes model calls; everything else is pure and unit-tested.
"""
import hashlib
import json
from collections import Counter
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import yaml
from django.conf import settings

from . import routing_matrix, triage, triage_ai

MARGIN = 0.05
BREAK_TOLERANCE = 2  # contract breaks are a handful per run, so one or two either way is chance
RUNS = 3
FIELDS = ("responsibility", "fault_domain", "verdict")


def cases_path() -> Path:
    return Path(settings.BASE_DIR) / "evals" / "triage_cases.yaml"


def baseline_path() -> Path:
    return Path(settings.BASE_DIR) / "evals" / "triage_baseline.json"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def load_cases(path: Path | None = None) -> list[dict]:
    return yaml.safe_load((path or cases_path()).read_text())["cases"]


def spans(case: dict) -> list:
    """A case's spans as the objects triage reads (ErrorSpan's attributes)."""
    return [SimpleNamespace(trace_id=f"eval-{case['id']}", span_id=f"{i:04x}", name=s.get("name", ""),
                            service=s.get("service", ""), status="ERROR", http_status=s.get("http_status"),
                            kind=s.get("kind", "server"), ts="2026-12-07T12:00:00+00:00")
            for i, s in enumerate(case["spans"], 1)]


def evidence(case: dict) -> str:
    """The case rendered exactly as triage renders a real incident's evidence for the model."""
    incident = SimpleNamespace(number=f"EVAL-{case['id']}", title=case["title"], source="session_check",
                               current_tier="T1")
    check = SimpleNamespace(id=case["id"], subject_kind="session", subject_hash=f"eval-{case['id']}",
                            verdict=f"errors_found:{len(case['spans'])}", window_from=None, window_to=None)
    return triage._evidence(incident, check, spans(case))[0]


def matched_by_matrix(case: dict):
    """The matrix's cell for this case, or None (every eval case must be None)."""
    return routing_matrix.classify(spans(case))


def score(case: dict, result) -> bool:
    """Full match: every expected field that isn't null equals the reply's."""
    return all(getattr(result, field) == want for field, want in case["expect"].items() if want is not None)


def summarize(outcomes: list[dict]) -> dict:
    """Aggregate per-run outcomes ({case, ok, broke, got}) into the report the gate compares."""
    total = len(outcomes)
    field_hits, field_totals, verdicts, confusion = Counter(), Counter(), {}, Counter()
    for o in outcomes:
        expect = o["case"]["expect"]
        confusion[f"{expect['verdict']} -> {o['got']['verdict'] if o['got'] else 'broken'}"] += 1
        bucket = verdicts.setdefault(expect["verdict"], Counter())
        bucket["runs"] += 1
        bucket["matches"] += o["ok"]
        for field in FIELDS:
            if expect[field] is None:
                continue
            field_totals[field] += 1
            field_hits[field] += bool(o["got"]) and o["got"].get(field) == expect[field]
    return {
        "runs": total,
        "full_match": round(sum(o["ok"] for o in outcomes) / total, 4) if total else 0.0,
        "contract_breaks": sum(o["broke"] for o in outcomes),
        "per_field": {f: round(field_hits[f] / field_totals[f], 4) for f in FIELDS if field_totals[f]},
        "per_verdict": {v: round(c["matches"] / c["runs"], 4) for v, c in sorted(verdicts.items())},
        "misses": sorted({o["case"]["id"] for o in outcomes if not o["ok"]}),
        # expected -> answered verdicts; "real -> false_positive" is the costly one: it auto-resolves
        "verdict_confusion": dict(sorted(confusion.items())),
    }


def gate(report: dict, baseline: dict | None) -> list[str]:
    """Why this report fails the gate against the baseline; empty when it passes."""
    if not baseline:
        return ["No baseline yet: record one with `make eval-triage UPDATE_BASELINE=1`."]
    if (report["provider"], report["model"]) != (baseline["provider"], baseline["model"]):
        return [f"No baseline for {report['provider']}/{report['model']} (the baseline is "
                f"{baseline['provider']}/{baseline['model']}); record one on purpose with UPDATE_BASELINE=1."]
    reasons = []
    floor = round(baseline["full_match"] - MARGIN, 4)
    if report["full_match"] < floor:
        reasons.append(f"Full-match accuracy {report['full_match']:.0%} is below the baseline "
                       f"{baseline['full_match']:.0%} minus {MARGIN:.0%}.")
    if report["contract_breaks"] > baseline["contract_breaks"] + BREAK_TOLERANCE:
        reasons.append(f"{report['contract_breaks']} contract break(s), baseline {baseline['contract_breaks']} "
                       f"plus a tolerance of {BREAK_TOLERANCE}.")
    return reasons


def fingerprint() -> dict:
    """What a baseline was measured against: the prompt and the case set."""
    return {"prompt_sha256": sha256(triage_ai.SYSTEM_PROMPT), "cases_sha256": sha256(cases_path().read_text())}


def _one(case: dict, text: str, models: Counter) -> dict:
    """One run of a case. ProviderUnavailable (no answer at all) propagates: the run stops rather
    than scoring non-answers as contract breaks."""
    try:
        result = triage_ai.classify(text)
    except triage_ai.ProviderUnavailable:
        raise
    except triage_ai.TriageError:
        return {"case": case, "ok": False, "broke": True, "got": None}
    models[result.model] += 1
    got = {f: getattr(result, f) for f in FIELDS}
    return {"case": case, "ok": score(case, result), "broke": False, "got": got}


def run(runs: int = RUNS, cases: list[dict] | None = None, progress=None) -> dict:
    """Run every case `runs` times through the configured triage provider and summarize."""
    cases = cases or load_cases()
    outcomes, models = [], Counter()
    for case in cases:
        text = evidence(case)
        for _ in range(runs):
            outcomes.append(_one(case, text, models))
            if progress:
                progress(outcomes[-1])
    report = summarize(outcomes)
    report.update(provider=(settings.TRIAGE_AI_PROVIDER or "stub").strip().lower(),
                  model=models.most_common(1)[0][0] if models else "unknown",
                  cases=len(cases), runs_per_case=runs, measured=date.today().isoformat(), **fingerprint())
    return report


def load_baseline() -> dict | None:
    path = baseline_path()
    return json.loads(path.read_text()) if path.exists() else None


def save_baseline(report: dict) -> None:
    baseline_path().write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
