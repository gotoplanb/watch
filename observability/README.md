# Observability

OpenTelemetry from day one (§4.8): Django (+ psycopg, requests) is auto-instrumented
(`backend/config/otel.py`) and exports **all three signals** over OTLP — **traces,
metrics, and logs** — to the **existing local Watchtower (LGTM) stack**: the **Grafana
Alloy** collector on the host (`4318` HTTP), which forwards to **Tempo** (traces),
**Prometheus** (metrics), and **Loki** (logs), viewed in `watchtower-grafana`
(http://localhost:3000). Logs go through the OTel `LoggingHandler`, so each line is
stamped with its trace id and links to the trace in Tempo. All three verified landing
under service `watch-backend` (Prometheus/Loki job `watch/watch-backend`).

The backend container reaches the host collector via
`OTEL_EXPORTER_OTLP_ENDPOINT=http://host.docker.internal:4318` (set in
`docker-compose.yml`). It does **not** run its own collector or LGTM — reuse, don't
rebuild.

## Seeing traces
1. `make up` (or `docker compose up -d`), then exercise the app (`make smoke`, or the
   browsable API).
2. Open Grafana → **Explore** → **Tempo** → search service `watch-backend`. HTTP
   request spans (and nested psycopg spans) appear there.

## Model calls (GenAI spans, #87)
Every AI seam (RCA draft, T1 triage, handoff brief, T1 nudge) opens one span per call
under the OpenTelemetry GenAI conventions (`backend/incidents/genai.py`), on every
provider including `stub`: `gen_ai.provider.name`, `gen_ai.request.model` (when Watch
names one), `gen_ai.response.model` (the model that ran), `gen_ai.usage.input_tokens` /
`output_tokens` (when the provider reports them), plus `watch.ai.seam` and
`watch.ai.outcome` (`ok` / `soft_fail`). Prompt and completion text are never recorded.
Background work (queued jobs, operations jobs, nudges) gets a `job {kind}` span
(`incidents/tracing.py`), so a model call nests under its request or job; the thread
queue carries the enqueuing request's context, so locally a handoff brief shows as
`POST …/escalate → job handoff → chat → Conduct`. In Tempo:
`{ span.watch.ai.seam != nil }`.

## `otel-collector-config.yaml`
Reference only — a standalone Collector pipeline (masking/redaction processors, LGTM
exporters) for environments **without** Watchtower. Not used by the local stack,
which sends straight to the Watchtower Alloy. Masked drains and telemetry-quality
monitors (§4.8) live in the Watchtower Alloy/collector config in the real estate.
