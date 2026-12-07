"""
A span for background work (watch#87). Request spans come from the Django instrumentation; a job
run by the worker, the thread queue or the operations loop has no parent of its own, so without
this a model call inside it would show up as a lone root span. `job()` gives it one:

  span name  "job {kind}" (kind CONSUMER), attributes watch.job.kind and watch.job.id

`parent` is the OTel context captured where the job was enqueued; the thread queue passes it so a
local job nests under the request that queued it. A no-op tracer (OTel off) costs nothing.
"""
from contextlib import contextmanager

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import SpanKind


def _tracer():
    return trace.get_tracer("watch.jobs")


def current_context():
    return otel_context.get_current()


@contextmanager
def job(kind: str, obj_id, parent=None):
    with _tracer().start_as_current_span(f"job {kind}", context=parent, kind=SpanKind.CONSUMER,
                                         attributes={"watch.job.kind": kind, "watch.job.id": str(obj_id)}) as span:
        yield span
