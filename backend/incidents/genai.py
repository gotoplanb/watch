"""
GenAI telemetry for the AI provider seams (watch#87, F-068).

Every seam that may call a model (RCA draft, T1 triage, handoff brief, T1 nudge, feed reply) opens one span per
call under the OpenTelemetry GenAI semantic conventions, on every provider including `stub`, so a
trace shows the model call under its request or job span whichever backend ran:

  span name   "{gen_ai.operation.name} {gen_ai.request.model}" (kind CLIENT)
  gen_ai.operation.name   "chat"
  gen_ai.provider.name    "aws.bedrock" | "conduct" | "stub"
  gen_ai.request.model    the model asked for, when Watch names one (Bedrock's model id, the stub)
  gen_ai.response.model   the model that actually ran (ADR-034 §4: Conduct reports it back)
  gen_ai.usage.input_tokens / output_tokens   when the provider reports them
  watch.ai.seam           rca | triage | handoff | nudge | feed_reply
  watch.ai.outcome        ok | soft_fail (a soft fail also sets error.type and ERROR status)

Prompt and completion content are never recorded: incident text can carry customer detail.
Where the spans go is the collector's choice (ADR-016); this module names no backend.
"""
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

OPERATION = "chat"
PROVIDER_NAMES = {"bedrock": "aws.bedrock"}


def _tracer():
    return trace.get_tracer("watch.genai")


class Call:
    """Handed to the seam inside `call()`: record what the provider reported back."""

    def __init__(self, span):
        self._span = span

    def record(self, result) -> None:
        """Take the response model and token counts off a provider result (DraftResult,
        TriageResult, BriefResult); counts are recorded only when the provider reported them."""
        model = getattr(result, "model", None)
        if model:
            self._span.set_attribute("gen_ai.response.model", model)
        for attr, key in (("input_tokens", "gen_ai.usage.input_tokens"),
                          ("output_tokens", "gen_ai.usage.output_tokens")):
            value = getattr(result, attr, None)
            if value is not None:
                self._span.set_attribute(key, int(value))


def request_model(provider: str) -> str | None:
    """The model Watch asks for, when it names one. Conduct routes by task type and picks the model
    itself, so its request model is unknown until `gen_ai.response.model` comes back."""
    if provider == "stub":
        return "local-stub"
    if provider == "bedrock":
        from django.conf import settings
        return settings.BEDROCK_MODEL_ID or None
    return None


@contextmanager
def call(seam: str, provider: str):
    """One GenAI span around one provider call. An exception marks the span a soft fail
    (the seams' callers degrade) and propagates unchanged."""
    model = request_model(provider)
    attributes = {"gen_ai.operation.name": OPERATION,
                  "gen_ai.provider.name": PROVIDER_NAMES.get(provider, provider),
                  "watch.ai.seam": seam}
    if model:
        attributes["gen_ai.request.model"] = model
    name = f"{OPERATION} {model}" if model else OPERATION
    with _tracer().start_as_current_span(name, kind=SpanKind.CLIENT, attributes=attributes,
                                         record_exception=False, set_status_on_exception=False) as span:
        try:
            yield Call(span)
        except Exception as exc:
            span.set_attribute("watch.ai.outcome", "soft_fail")
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(Status(StatusCode.ERROR, str(exc)[:200]))
            raise
        span.set_attribute("watch.ai.outcome", "ok")
