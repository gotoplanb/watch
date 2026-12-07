"""
Pluggable AI-RCA provider seam (ADR-033 → ADR-034, watch#41).

The RCA assembly (`services.rca_markdown`) is the clean, reviewable input a human edits. The
AI draft consumes that same text and writes the narrative sections. This module is the ONE
place that decides *which backend* runs and hands it a single, shared instruction prompt — so
the instruction is byte-identical no matter who drafts:

  - `stub`    — a deterministic, clearly-marked local draft (no network); default, and what
                hermetic tests use.
  - `bedrock` — Claude Sonnet on Amazon Bedrock (ADR-033); the deployed/cloud backend, inside
                the account IAM/VPC/CloudWatch boundary.
  - `conduct` — local models via the `conduct` project (watch#41); a synchronous HTTP call, the
                local-dev backend, no AWS or model-access grant needed.

`SYSTEM_PROMPT` lives here (not in a provider) precisely so both backends receive the identical
string with no drift — Bedrock puts it in the Converse `system` block, Conduct in `system_prompt`.
Provider modules are imported lazily inside `draft()` to keep this module free of a boto3/requests
import cost (and of import cycles — the providers import `DraftError`/`DraftResult` from here).
"""
import logging
from dataclasses import dataclass

from django.conf import settings

logger = logging.getLogger(__name__)


class DraftError(RuntimeError):
    """Any provider failure (unreachable / not-authorized / malformed / empty). Callers degrade
    gracefully — the view flashes a message and leaves the existing document untouched."""


@dataclass(frozen=True)
class DraftResult:
    """A finished draft plus the provenance the timeline event records — the provider that ran
    and the model it actually used (Conduct/Bedrock report the concrete model back)."""
    text: str
    provider: str
    model: str
    input_tokens: int | None = None  # as the provider reports them (GenAI telemetry, #87)
    output_tokens: int | None = None


# The RCA's sections (#79), in order: (key, heading). The model writes exactly these headings so
# its reply splits into one draft per section.
SECTIONS = [
    ("summary", "Summary"), ("impact", "Impact"), ("timeline", "Timeline"), ("root_cause", "Root cause"),
    ("five_whys", "Five whys"), ("contributing_factors", "Contributing factors"),
    ("detection_gaps", "Detection gaps"), ("escalation_audit", "Escalation correctness audit"),
    ("defect_classification", "Defect classification"), ("corrective_actions", "Corrective actions"),
]

# Single source of truth for the RCA instruction — handed identically to every backend.
SYSTEM_PROMPT = (
    "You are a senior site-reliability engineer drafting a concise, factual root-cause analysis "
    "(RCA) from a case's assembled history. Return GitHub-flavoured Markdown with exactly these "
    "level-2 headings, in order: " + ", ".join(f"`## {heading}`" for _, heading in SECTIONS) + ". "
    "Timeline: tight, only the load-bearing events. Five whys: a numbered chain. Escalation "
    "correctness audit: for each tier move and specialist engagement, was it right and timely? "
    "Defect classification: functional, process, or both, with one line why. Corrective actions: "
    "concrete, actionable items. Ground every statement in the provided history; do NOT invent "
    "facts, causes, metrics, or names that are not present. Where the evidence is thin, say so "
    "rather than speculating. Keep a blameless, matter-of-fact tone."
)


def split_sections(markdown: str) -> dict:
    """A drafted RCA split by its `## Heading`s into {section key: text}; unknown headings are dropped."""
    keys = {heading.lower(): key for key, heading in SECTIONS}
    out, current, lines = {}, None, []
    for line in markdown.splitlines():
        if line.startswith("## "):
            if current:
                out[current] = "\n".join(lines).strip()
            current, lines = keys.get(line[3:].strip().lower()), []
        elif current:
            lines.append(line)
    if current:
        out[current] = "\n".join(lines).strip()
    return {key: text for key, text in out.items() if text}


def _stub(source_markdown: str) -> DraftResult:
    """Deterministic local/test draft — clearly marked so it's never mistaken for a real one."""
    note = ("_AI draft generated locally (RCA_AI_PROVIDER=stub); point RCA_AI_PROVIDER at `conduct` "
            "(local models) or `bedrock` for a real model draft._")
    first = next((line for line in source_markdown.splitlines() if line.startswith("# ")), "# RCA")
    parts = [f"## {heading}\n\n{note} Drafted from: {first[2:]}." for _, heading in SECTIONS]
    return DraftResult(text="\n\n".join(parts), provider="stub", model="local-stub")


def draft(source_markdown: str) -> DraftResult:
    """Draft an RCA from the assembled timeline via the configured provider. Raises DraftError on
    any failure so callers can degrade to the existing document."""
    from . import genai
    provider = (settings.RCA_AI_PROVIDER or "stub").strip().lower()
    with genai.call("rca", provider) as call:
        result = _draft(provider, source_markdown)
        call.record(result)
    return result


def _draft(provider: str, source_markdown: str) -> DraftResult:
    if provider == "stub":
        return _stub(source_markdown)
    if provider == "bedrock":
        from . import bedrock
        return bedrock.draft(SYSTEM_PROMPT, source_markdown)
    if provider == "conduct":
        from . import conduct
        return conduct.draft(SYSTEM_PROMPT, source_markdown)
    raise DraftError(f"unknown RCA_AI_PROVIDER {provider!r} (expected stub|bedrock|conduct)")
