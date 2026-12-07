"""GenAI telemetry at the AI provider seams (watch#87): one span per model call, on every provider
including the stub, with the GenAI semantic-convention attributes and no prompt or completion text."""
from unittest import mock

import pytest
from django.utils import timezone
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from incidents import assistant, bedrock, conduct, genai, handoff_ai, rca_ai, triage_ai
from incidents.tests.factories import make_incident

SECRET = "customer detail that must never reach a span"


@pytest.fixture
def spans(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(genai, "_tracer", lambda: provider.get_tracer("test"))
    return exporter


def _only(exporter):
    finished = exporter.get_finished_spans()
    assert len(finished) == 1, [s.name for s in finished]
    return finished[0]


def _no_content(span):
    assert all(SECRET not in str(value) for value in span.attributes.values())


def _conduct_ok(settings, response="ok", tokens=(120, 30)):
    settings.CONDUCT_BASE_URL, settings.CONDUCT_API_KEY = "http://conduct.test", "cdt_test"
    body = {"status": "complete", "model_used": "gemma4:e4b", "response": response,
            "tokens_in": tokens[0], "tokens_out": tokens[1]}
    return mock.patch.object(conduct.requests, "post",
                             return_value=mock.Mock(status_code=200, json=mock.Mock(return_value=body)))


def test_stub_rca_draft_emits_a_genai_span(settings, spans):
    settings.RCA_AI_PROVIDER = "stub"
    rca_ai.draft(f"# CASE-1\n{SECRET}")
    span = _only(spans)
    assert span.name == "chat local-stub"
    assert span.kind == SpanKind.CLIENT
    assert span.attributes["gen_ai.operation.name"] == "chat"
    assert span.attributes["gen_ai.provider.name"] == "stub"
    assert span.attributes["gen_ai.request.model"] == "local-stub"
    assert span.attributes["gen_ai.response.model"] == "local-stub"
    assert span.attributes["watch.ai.seam"] == "rca"
    assert span.attributes["watch.ai.outcome"] == "ok"
    assert "gen_ai.usage.input_tokens" not in span.attributes
    _no_content(span)


def test_conduct_triage_records_the_model_that_ran_and_its_tokens(settings, spans):
    settings.TRIAGE_AI_PROVIDER = "conduct"
    reply = ('{"responsibility": "internal", "fault_domain": "software", "verdict": "real", '
             '"confidence": 0.8, "rationale": "5xx"}')
    with _conduct_ok(settings, response=reply):
        result = triage_ai.classify(SECRET)
    assert (result.input_tokens, result.output_tokens) == (120, 30)
    span = _only(spans)
    assert span.name == "chat"  # Conduct picks the model itself; Watch doesn't request one
    assert "gen_ai.request.model" not in span.attributes
    assert span.attributes["gen_ai.provider.name"] == "conduct"
    assert span.attributes["gen_ai.response.model"] == "gemma4:e4b"
    assert span.attributes["gen_ai.usage.input_tokens"] == 120
    assert span.attributes["gen_ai.usage.output_tokens"] == 30
    assert span.attributes["watch.ai.seam"] == "triage"
    _no_content(span)


def test_a_failed_call_is_a_soft_fail_span_and_still_raises(settings, spans):
    settings.TRIAGE_AI_PROVIDER = "conduct"
    with _conduct_ok(settings, response="not json"), pytest.raises(triage_ai.TriageError):
        triage_ai.classify("evidence")
    span = _only(spans)
    assert span.attributes["watch.ai.outcome"] == "soft_fail"
    assert span.attributes["error.type"] == "TriageError"
    assert span.status.status_code == StatusCode.ERROR


def test_bedrock_handoff_brief_names_the_requested_model_and_usage(settings, spans):
    settings.HANDOFF_AI_PROVIDER = "bedrock"
    settings.BEDROCK_MODEL_ID = "us.anthropic.claude-sonnet"
    fake = mock.Mock()
    fake.converse.return_value = {"output": {"message": {"content": [{"text": "WHAT HAS HAPPENED\nx"}]}},
                                  "usage": {"inputTokens": 900, "outputTokens": 80}}
    ctx = {"auto": True, "from_tier": "T1", "to_tier": "T2", "open_for": "5m", "source": "test",
           "event_count": 1}
    with mock.patch.object(bedrock.boto3, "client", return_value=fake):
        result = handoff_ai.brief(ctx, SECRET)
    assert (result.input_tokens, result.output_tokens) == (900, 80)
    span = _only(spans)
    assert span.name == "chat us.anthropic.claude-sonnet"
    assert span.attributes["gen_ai.provider.name"] == "aws.bedrock"
    assert span.attributes["gen_ai.request.model"] == "us.anthropic.claude-sonnet"
    assert span.attributes["gen_ai.usage.input_tokens"] == 900
    assert span.attributes["watch.ai.seam"] == "handoff"
    _no_content(span)


def test_bedrock_without_a_model_id_has_no_request_model(settings):
    settings.BEDROCK_MODEL_ID = ""
    assert genai.request_model("bedrock") is None


@pytest.mark.django_db
def test_nudge_spans_the_model_call_and_the_stub_fallback(settings, spans, monkeypatch):
    case = make_incident(acknowledged_at=timezone.now())
    settings.NUDGE_AI_PROVIDER = "stub"
    assistant._nudge_text(case, None)
    span = _only(spans)
    assert (span.attributes["watch.ai.seam"], span.attributes["gen_ai.provider.name"]) == ("nudge", "stub")

    spans.clear()
    settings.NUDGE_AI_PROVIDER = "conduct"
    monkeypatch.setattr(conduct, "draft", mock.Mock(side_effect=rca_ai.DraftError("down")))
    assert assistant._nudge_text(case, None)[1] == "stub"
    failed, fallback = spans.get_finished_spans()
    assert failed.attributes["watch.ai.outcome"] == "soft_fail"
    assert failed.attributes["gen_ai.provider.name"] == "conduct"
    assert fallback.attributes["gen_ai.provider.name"] == "stub"


def test_the_span_nests_under_the_callers_span(settings, spans):
    settings.RCA_AI_PROVIDER = "stub"
    tracer = genai._tracer()
    with tracer.start_as_current_span("POST /api/cases/CASE-1/rca/draft") as parent:
        rca_ai.draft("# CASE-1")
    child = next(s for s in spans.get_finished_spans() if s.name.startswith("chat"))
    assert child.parent.span_id == parent.get_span_context().span_id


@pytest.fixture
def job_spans(spans, monkeypatch):
    from incidents import tracing
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    monkeypatch.setattr(tracing, "_tracer", lambda: provider.get_tracer("jobs"))
    monkeypatch.setattr(genai, "_tracer", lambda: provider.get_tracer("genai"))
    return spans


def test_a_queued_job_gets_a_span_and_nests_under_the_enqueuing_context(job_spans, monkeypatch):
    from incidents import queue, services, tracing
    monkeypatch.setattr(services, "write_handoff_brief", lambda pk: None)
    with tracing._tracer().start_as_current_span("POST /api/cases/x/escalate") as request:
        parent = tracing.current_context()
    queue.run_job("handoff", 42, parent=parent)
    span = next(s for s in job_spans.get_finished_spans() if s.name == "job handoff")
    assert span.kind == SpanKind.CONSUMER
    assert span.attributes["watch.job.kind"] == "handoff"
    assert span.attributes["watch.job.id"] == "42"
    assert span.parent.span_id == request.get_span_context().span_id


def test_the_thread_queue_hands_the_request_context_to_its_job(monkeypatch):
    from incidents import queue
    seen = {}
    monkeypatch.setattr(queue, "run_job", lambda kind, pk, parent=None: seen.update(parent=parent))

    class Inline:
        def __init__(self, target, **_):
            self.target = target

        def start(self):
            self.target()
    monkeypatch.setattr(queue.threading, "Thread", Inline)
    queue._thread_run("handoff", 1)
    assert seen["parent"] is not None


def test_an_operations_job_runs_inside_a_job_span(job_spans, monkeypatch):
    from incidents.management.commands import operations_tick
    monkeypatch.setattr(operations_tick, "close_old_connections", lambda: None)
    monkeypatch.setattr(operations_tick.automation, "run", lambda pk: None)
    operations_tick.run_job("assessment", 7)
    assert [s.name for s in job_spans.get_finished_spans()] == ["job assessment"]
