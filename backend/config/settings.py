"""
Django settings for the Watch v1 slice.

Config posture (spec §4.3): plain config inline via env vars; in prod, secrets
arrive through the task definition `secrets` block (SSM SecureString / Secrets
Manager), never inline. This file reads os.environ only — it has no secret values.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


def _bool(key: str, default: bool = False) -> bool:
    return _env(key, "1" if default else "0") in ("1", "true", "True", "yes")


SECRET_KEY = _env("DJANGO_SECRET_KEY", "dev-insecure-change-me")
DEBUG = _bool("DJANGO_DEBUG", False)
ALLOWED_HOSTS = [h for h in _env("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h]

# Behind a TLS-terminating ALB (§4.3): trust X-Forwarded-Proto so request.is_secure() is
# correct, and trust the public HTTPS origin for CSRF (Django checks POST Origin against this).
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
CSRF_TRUSTED_ORIGINS = [o for o in _env("CSRF_TRUSTED_ORIGINS", "").split(",") if o]
# Secure cookies only when fronted by HTTPS (env-gated so local http still works).
SESSION_COOKIE_SECURE = _bool("SESSION_COOKIE_SECURE", False)
CSRF_COOKIE_SECURE = _bool("CSRF_COOKIE_SECURE", False)

# HSTS (#30): tell browsers to stay on HTTPS. Env-gated — 0 disables (local http); the ALB
# terminates TLS so this emits on request.is_secure() via SECURE_PROXY_SSL_HEADER above.
# include_subdomains scopes only to watch.'s subdomains (not the apex); preload stays off
# (hard to reverse — opt in deliberately).
SECURE_HSTS_SECONDS = int(_env("SECURE_HSTS_SECONDS", "0") or "0")
SECURE_HSTS_INCLUDE_SUBDOMAINS = _bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", True)
SECURE_HSTS_PRELOAD = _bool("SECURE_HSTS_PRELOAD", False)

# Security response headers (#37, surfaced by the #32 DAST scan). Safe defaults — never break
# the UI: DENY framing, no MIME sniffing, a trimmed referrer, a restrictive Permissions-Policy,
# and a CSP permissive enough for the /ui's CDN deps (Tailwind Play + Alpine/HTMX from unpkg —
# they need unsafe-eval + inline styles) while locking down everything else. Overridable via env.
X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
PERMISSIONS_POLICY = _env(
    "PERMISSIONS_POLICY",
    "geolocation=(), microphone=(), camera=(), payment=(), usb=(), interest-cohort=()",
)
CONTENT_SECURITY_POLICY = _env(
    "CONTENT_SECURITY_POLICY",
    "default-src 'self'; "
    # #75: the theme is compiled CSS and every script is vendored, so nothing loads from a CDN.
    # 'unsafe-eval' stays for Alpine's attribute expressions; 'unsafe-inline' styles for [x-cloak].
    "script-src 'self' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'",
)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "incidents",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",  # /static/ in the cloud image; runserver serves it locally (ADR-072)
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "incidents.session_tagging.SessionTaggingMiddleware",  # session.id + session.user on spans (ADR-022)
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",  # X-Frame-Options (#37)
    "config.security_headers.SecurityHeadersMiddleware",  # CSP + Permissions-Policy (#37)
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "builtins": ["incidents.templatetags.watch_ui"],
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "incidents.session_tagging.session_id",  # session correlation id in /ui/ (ADR-022)
                "incidents.mode_context.operating_mode",  # the race band on every page (ADR-053)
                "incidents.ui.recipes",  # {{ ui.btn }} … the /ui/ class recipes (#75)
            ],
        },
    },
]

# --- Data: RDS Postgres Multi-AZ in prod; container locally (§4.3) ---
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": _env("POSTGRES_DB", "watch"),
        "USER": _env("POSTGRES_USER", "watch"),
        "PASSWORD": _env("POSTGRES_PASSWORD", "watch"),
        "HOST": _env("POSTGRES_HOST", "localhost"),
        "PORT": _env("POSTGRES_PORT", "5432"),
    }
}

# --- Sessions externalized to Valkey (ADR-008, §4.3): stateless tasks ---
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": _env("VALKEY_URL", "redis://localhost:6379/0"),
        "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
    }
}
SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_CACHE_ALIAS = "default"
# Session lifetime (ADR-008): long, ROLLING sessions. SESSION_SAVE_EVERY_REQUEST re-saves the session
# on every request, so its Valkey TTL slides forward — an *active* user is never logged out; only
# ~SESSION_COOKIE_AGE of inactivity expires it. Persistent cookie (survives browser close). Env-tunable.
SESSION_COOKIE_AGE = int(_env("SESSION_COOKIE_AGE", str(14 * 24 * 3600)))  # 14 days of inactivity
SESSION_SAVE_EVERY_REQUEST = True
SESSION_EXPIRE_AT_BROWSER_CLOSE = False

# Applied wherever a password is set via a form (e.g. the /ui change-password flow, ADR-008) — not to
# set_password() calls like seed_demo. The standard trio rejects common/weak, user-similar, and
# all-numeric passwords on top of the length floor.
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# @login_required (UI, ADR-011) redirects here; the DRF/Django auth login honors ?next.
LOGIN_URL = "/api-auth/login/"
LOGIN_REDIRECT_URL = "/ui/assessments/"

REST_FRAMEWORK = {
    # ADR-008: session auth (cookies in Valkey). OIDC/SSO is a clean seam — add a
    # DRF auth class here later; nothing else changes.
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
        # ADR-056: wm_ key / OAuth bearer, so the `wt` CLI can act as a user.
        "incidents.authentication.UserBearerAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    # ADR-027: the only anonymous write path (the public status-page report form) is
    # bounded per-IP. Rate is env-tunable so a noisy source can be clamped without a deploy.
    "DEFAULT_THROTTLE_RATES": {
        "public_report": _env("PUBLIC_REPORT_THROTTLE", "10/min"),
    },
}

# --- Feature flags (ADR-003): thin seam, provider selected by env ---
FLAGS_PROVIDER = _env("FLAGS_PROVIDER", "memory")  # memory | appconfig
APPCONFIG_AGENT_URL = _env("APPCONFIG_AGENT_URL", "http://localhost:2772")
APPCONFIG_APPLICATION = _env("APPCONFIG_APPLICATION", "watch")
APPCONFIG_ENVIRONMENT = _env("APPCONFIG_ENVIRONMENT", "local")
APPCONFIG_PROFILE = _env("APPCONFIG_PROFILE", "flags")

# --- Escalation engine (ADR-001/007) ---
AWS_REGION = _env("AWS_REGION", "us-east-1")
ESCALATION_STATE_MACHINE_ARN = _env("ESCALATION_STATE_MACHINE_ARN", "")
ESCALATION_LOCAL_MODE = _bool("ESCALATION_LOCAL_MODE", True)
# Point boto3 at Step Functions Local (e.g. http://localhost:8083) for the real local
# engine; empty = real AWS. The local Lambda shim listens on LAMBDA_SHIM_PORT.
ESCALATION_ENDPOINT_URL = _env("ESCALATION_ENDPOINT_URL", "")
LAMBDA_SHIM_PORT = int(_env("LAMBDA_SHIM_PORT", "9050"))

# Tier SLAs and every other deadline live in the timer catalog (incidents/timers.py, ADR-070).
# ADR-053 §2: the AI suggests race mode after this many real, internal faults in this many minutes.
RACE_SUGGEST_AFTER = int(_env("RACE_SUGGEST_AFTER", "3"))
RACE_SUGGEST_WINDOW_MINUTES = int(_env("RACE_SUGGEST_WINDOW_MINUTES", "30"))

# --- AI-drafted RCA: pluggable provider (ADR-033/034) ---
# Flag-gated (`rca_ai_draft`, ADR-003); consumes the same rca_markdown assembly a human reviews.
# One instruction prompt (incidents.rca_ai.SYSTEM_PROMPT) is handed to whichever backend runs:
#   RCA_AI_PROVIDER=stub    — deterministic local draft, no network (default; hermetic tests).
#   RCA_AI_PROVIDER=bedrock — Claude Sonnet on Bedrock (deployed; inside the account boundary,
#                             ADR-033). Needs per-account Bedrock model access (manual console step).
#   RCA_AI_PROVIDER=conduct — local models via the conduct project (local dev; sync HTTP, no AWS).
RCA_AI_PROVIDER = _env("RCA_AI_PROVIDER", "stub")

# T1 triage assistant (ADR-036) — same provider discipline as RCA (stub | bedrock | conduct);
# the assistant is the FALLBACK: the routing matrix classifies deterministically first (ADR-037)
# and disposition is always the matrix table lookup.
TRIAGE_AI_PROVIDER = _env("TRIAGE_AI_PROVIDER", "stub")
# Tier handoff briefs (ADR-040) — same provider discipline; the stub is a real deterministic
# brief from incident data, so the feature needs no model to be useful.
HANDOFF_AI_PROVIDER = _env("HANDOFF_AI_PROVIDER", "stub")
# The issue tracker the answer's "open a bug" route uses (ADR-086): Jira's REST API v2, or the local
# stand-in (`make jira-standin`). Unset URL = no tracker: a bug route fails visibly instead of opening.
JIRA_URL = _env("JIRA_URL", "").rstrip("/")
JIRA_PROJECT = _env("JIRA_PROJECT", "WATCH")
JIRA_ISSUE_TYPE = _env("JIRA_ISSUE_TYPE", "Bug")
JIRA_USER = _env("JIRA_USER", "")
JIRA_TOKEN = _env("JIRA_TOKEN", "")

# Telemetry quiet mode (ADR-088): Watch lifts a service's quiet-mode flag while a case is open and
# restores it after. AppConfig (Watch's own flags) writes the local agent file in dev, or deploys a new
# version in AWS; LaunchDarkly (watched services) needs a token whose role can only change those flags.
QUIET_MAX_LIFTS = int(_env("QUIET_MAX_LIFTS", "5"))  # services lifted at once, across all cases
QUIET_APPCONFIG_MODE = _env("QUIET_APPCONFIG_MODE", "file")  # file | aws
QUIET_APPCONFIG_FILE = _env("QUIET_APPCONFIG_FILE", str(BASE_DIR.parent / "local" / "flags" / "watch:local:flags"))
QUIET_APPCONFIG_APPLICATION_ID = _env("QUIET_APPCONFIG_APPLICATION_ID", "")
QUIET_APPCONFIG_ENVIRONMENT_ID = _env("QUIET_APPCONFIG_ENVIRONMENT_ID", "")
QUIET_APPCONFIG_PROFILE_ID = _env("QUIET_APPCONFIG_PROFILE_ID", "")
QUIET_APPCONFIG_STRATEGY_ID = _env("QUIET_APPCONFIG_STRATEGY_ID", "AppConfig.AllAtOnce")
LAUNCHDARKLY_URL = _env("LAUNCHDARKLY_URL", "https://app.launchdarkly.com")
LAUNCHDARKLY_PROJECT = _env("LAUNCHDARKLY_PROJECT", "")
LAUNCHDARKLY_TOKEN = _env("LAUNCHDARKLY_TOKEN", "")
# Watch follows its own quiet-mode flag: the lowest level its logs emit, read from AppConfig.
QUIET_LOGGING = _bool("QUIET_LOGGING", False)
QUIET_LOGGING_FLAG = _env("QUIET_LOGGING_FLAG", "telemetry-quiet-mode-watch")
# What each impact level means here (ADR-085): shown wherever impact is chosen, and in reports.
# Override with IMPACT_LOW / IMPACT_MODERATE / IMPACT_HIGH.
IMPACT_SCALE = {
    "low": _env("IMPACT_LOW", "under 5% of users affected"),
    "moderate": _env("IMPACT_MODERATE", "5% to 20% of users affected"),
    "high": _env("IMPACT_HIGH", "more than 20% of users affected"),
}
# The declarative triage policy document (ADR-037) — human-readable AND machine-loaded.
TRIAGE_MATRIX_PATH = _env("TRIAGE_MATRIX_PATH", str(BASE_DIR / "triage-matrix.yaml"))

# MCP server (ADR-038) — a separate process from the same image (manage.py mcp, :8011 local).
# MCP_PUBLIC_BASE_URL is the resource origin (metadata + transport-security allowlist);
# WATCH_PUBLIC_BASE_URL is the OAuth authorization server (this Django app).
MCP_PUBLIC_BASE_URL = _env("MCP_PUBLIC_BASE_URL", "http://localhost:8011")
WATCH_PUBLIC_BASE_URL = _env("WATCH_PUBLIC_BASE_URL", "http://localhost:8010")
# The public status page (ADR-011), hosted apart from the app. Each deployment sets its own; empty
# hides the link. The default is the local one (`make status-page`).
WATCH_STATUS_PAGE_URL = _env("WATCH_STATUS_PAGE_URL", "http://localhost:5173")

# Bedrock backend
BEDROCK_REGION = _env("BEDROCK_REGION", AWS_REGION)
BEDROCK_MODEL_ID = _env("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-4-20250514-v1:0")
BEDROCK_MAX_TOKENS = int(_env("BEDROCK_MAX_TOKENS", "2000"))

# Conduct backend (watch#41). Key comes from .env locally; SSM/Secrets Manager if ever used in cloud.
# Default targets the host-side loop (localhost); .env / HOSTENV set the real value per context
# (host.docker.internal in-compose). Kept as localhost so the local dev endpoint isn't flagged as
# a clear-text-http risk — Conduct is a same-host dev dependency, never a remote plaintext call.
CONDUCT_BASE_URL = _env("CONDUCT_BASE_URL", "http://localhost:8000")
CONDUCT_API_KEY = _env("CONDUCT_API_KEY", "")
CONDUCT_TASK_TYPE = _env("CONDUCT_TASK_TYPE", "tier_2")  # routing rule → model tier in Conduct
CONDUCT_TIMEOUT = int(_env("CONDUCT_TIMEOUT", "60"))
# Optional: ask Conduct for a specific model, and declare the data's sensitivity (Conduct sends only
# `public` data to cloud models). Empty = Conduct's routing rule decides. The triage eval sets both
# for its comparison runs (synthetic cases are public); see ADR-075.
CONDUCT_MODEL = _env("CONDUCT_MODEL", "")
CONDUCT_SENSITIVITY = _env("CONDUCT_SENSITIVITY", "")

# --- Escalation paging (ADR-013): page the on-call via ntfy on a real tier entry ---
# The `paging_enabled` control itself is a rollout mode read via the flags seam (ADR-014), not here.
# Which provider delivers pages (ADR-066): "ntfy" locally, "grafana_irm" in deployed environments.
PAGING_PROVIDER = _env("PAGING_PROVIDER", "ntfy")
# The IRM formatted-webhook integration URL. It carries its own secret: SSM in deployed envs.
GRAFANA_IRM_WEBHOOK_URL = _env("GRAFANA_IRM_WEBHOOK_URL", "")
# ADR-066 §7: IRM schedules are the on-call system of record; Watch copies them read-only.
# IRM_SCHEDULE_IDS = "T1:<id>,T2:<id>,T3:<id>". Sync is on when it and the token are both set;
# locally (unset) shifts stay editable in Watch. The token is a Grafana service-account token.
GRAFANA_IRM_URL = _env("GRAFANA_IRM_URL", "")  # the stack, e.g. https://<stack>.grafana.net
GRAFANA_IRM_TOKEN = _env("GRAFANA_IRM_TOKEN", "")
IRM_SCHEDULE_IDS = _env("IRM_SCHEDULE_IDS", "")
IRM_SYNC_INTERVAL_SECONDS = int(_env("IRM_SYNC_INTERVAL_SECONDS", "300"))
IRM_SYNC_DAYS = int(_env("IRM_SYNC_DAYS", "14"))
PAGING_ENV = _env("PAGING_ENV", "local")  # topic namespace: watch-<env>-user-<id> / -tier-<T>
NTFY_BASE_URL = _env("NTFY_BASE_URL", "https://ntfy.sh")
NTFY_TOKEN = _env("NTFY_TOKEN", "")  # empty for public ntfy.sh; access token / self-host for prod
# Secret salt mixed into paging topic names so they can't be derived from the (public) source
# (ADR-013). Empty → plain topics (local default). Prod: an SSM secret, like NTFY_TOKEN.
NTFY_TOPIC_SECRET = _env("NTFY_TOPIC_SECRET", "")

# --- Intake webhook auth (ADR-008): machine-to-machine shared secret ---
INTAKE_WEBHOOK_SECRET = _env("INTAKE_WEBHOOK_SECRET", "")
# ADR-029: server secret from which each user's ops-ingest API key is derived (HMAC). Prod: SSM.
API_KEY_SECRET = _env("API_KEY_SECRET", "")
# ADR-058: the subdomain Watch sends from and receives on (SES in the cloud). Outbound Message-IDs use
# it, so replies can be traced back; mail From this domain is never taken in (no loops).
WATCH_EMAIL_DOMAIN = _env("WATCH_EMAIL_DOMAIN", "local.example.test")

# CORS origin allowed to read the public /api/status posture (ADR-011). Default open
# for the local status-page SPA; set to the CloudFront/status domain in prod.
STATUS_PAGE_CORS_ORIGIN = _env("STATUS_PAGE_CORS_ORIGIN", "*")

# Passwords `seed_demo` assigns — split so the superuser isn't the same guessable value as the
# tier users. Dev-friendly defaults; set both in .env (non-guessable) on any tunnel-exposed box.
SEED_USER_PASSWORD = _env("SEED_USER_PASSWORD", "watch")
SEED_ADMIN_PASSWORD = _env("SEED_ADMIN_PASSWORD", "admin")

# --- Status SSE feed (ADR-024) ---
# The SSE stream re-checks posture every POLL seconds and recycles after MAX_SECONDS (the
# EventSource auto-reconnects) so no connection is held indefinitely.
STATUS_STREAM_POLL_SECONDS = int(_env("STATUS_STREAM_POLL_SECONDS", "3") or "3")
STATUS_STREAM_MAX_SECONDS = int(_env("STATUS_STREAM_MAX_SECONDS", "300") or "300")

# Volatile payload fields stripped before hashing the dedupe key (ADR-009).
# Per-source config; this is the v1 default set.
INTAKE_VOLATILE_FIELDS = ["timestamp", "firedAt", "deliveryId", "messageId", "sequence"]

# --- Observability (OTel — §4.8) ---
OTEL_ENABLED = _bool("OTEL_ENABLED", False)
OTEL_SERVICE_NAME = _env("OTEL_SERVICE_NAME", "watch-backend")
OTEL_EXPORTER_OTLP_ENDPOINT = _env("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")

# --- Session Check (ADR-022) ---
# Stable, non-rotated per-env secret keying HMAC(user id) -> session.user span attr. Rotating it
# orphans already-emitted spans. Empty => user-subject lookups disabled (session-id still works).
SESSION_USER_HMAC_KEY = _env("SESSION_USER_HMAC_KEY", "")
# M2M shared secret for the inbound Session Check webhook (like the intake secret, ADR-008).
CHECKS_WEBHOOK_SECRET = _env("CHECKS_WEBHOOK_SECRET", "")
# Run the check synchronously in-process (local/dev); the cloud path enqueues to SQS + a worker.
CHECKS_LOCAL_MODE = _bool("CHECKS_LOCAL_MODE", True)
# Trace backend the worker queries for error spans (ADR-026): none | tempo | grafana_cloud |
# datadog | sumologic. tempo/grafana_cloud are Watch's own telemetry; datadog/sumologic are
# query-only adapters onto EXISTING (work) telemetry — Watch-as-an-SRE-tool, no ingest here.
TRACE_STORE_PROVIDER = _env("TRACE_STORE_PROVIDER", "none")
TEMPO_QUERY_URL = _env("TEMPO_QUERY_URL", "http://localhost:3200")  # in-VPC Tempo query-frontend base
# Grafana Cloud Tempo (managed): HTTPS + basic auth (user = instance id, token = access-policy token).
GRAFANA_CLOUD_TEMPO_URL = _env("GRAFANA_CLOUD_TEMPO_URL", "")
GRAFANA_CLOUD_TEMPO_USER = _env("GRAFANA_CLOUD_TEMPO_USER", "")
GRAFANA_CLOUD_TEMPO_TOKEN = _env("GRAFANA_CLOUD_TEMPO_TOKEN", "")  # secret (SSM in prod)
# Datadog APM spans search (v2). Keys are secrets (SSM in prod); site e.g. datadoghq.com | us5... | eu.
DATADOG_SITE = _env("DATADOG_SITE", "datadoghq.com")
DATADOG_API_KEY = _env("DATADOG_API_KEY", "")
DATADOG_APP_KEY = _env("DATADOG_APP_KEY", "")
# Sumo Logic tracing (Search Job API). accessId/accessKey are secrets (SSM in prod); endpoint is
# region-specific, e.g. https://api.us2.sumologic.com.
SUMO_API_ENDPOINT = _env("SUMO_API_ENDPOINT", "")
SUMO_ACCESS_ID = _env("SUMO_ACCESS_ID", "")
SUMO_ACCESS_KEY = _env("SUMO_ACCESS_KEY", "")
# Default lookback when a check omits an explicit window (seconds).
CHECKS_DEFAULT_LOOKBACK_SECONDS = int(_env("CHECKS_DEFAULT_LOOKBACK_SECONDS", "3600") or "3600")
# Trace retention — a window fully older than this returns `aged_out` (never a false clean).
CHECKS_TRACE_RETENTION_SECONDS = int(_env("CHECKS_TRACE_RETENTION_SECONDS", "2592000") or "2592000")

# --- Outbound event webhooks (ADR-023) ---
# Deliver synchronously in-process (local/dev); the cloud path records `pending` and enqueues to SQS.
WEBHOOKS_LOCAL_MODE = _bool("WEBHOOKS_LOCAL_MODE", True)
# Signing secret for the loopback /api/webhook-echo receiver — a self-contained target for Watch's
# OWN outbound webhooks so the outbound path is verifiable locally + on staging (the E2E dogfood
# health check, ADR-022/023). Not for prod partner traffic. Point a subscription's secret at this.
WEBHOOK_ECHO_SECRET = _env("WEBHOOK_ECHO_SECRET", "")

# --- Async job queue + worker (ADR-025) ---
# Where the domain hands async work: local (no-op; work runs inline) | thread (local-dev async: a
# daemon thread, not durable — ADR-042) | sqs (send to WATCH_QUEUE_URL).
QUEUE_PROVIDER = _env("QUEUE_PROVIDER", "local")
WATCH_QUEUE_URL = _env("WATCH_QUEUE_URL", "")
# run_sqs_worker long-poll + visibility knobs (seconds) and batch size.
WORKER_WAIT_SECONDS = int(_env("WORKER_WAIT_SECONDS", "20") or "20")  # SQS long-poll
WORKER_VISIBILITY_SECONDS = int(_env("WORKER_VISIBILITY_SECONDS", "60") or "60")
WORKER_BATCH_SIZE = int(_env("WORKER_BATCH_SIZE", "10") or "10")

STATIC_URL = "static/"
WATCH_DELIVERY_MODE = _env("WATCH_DELIVERY_MODE", "local")
# ADR-051: auto-send is the `update_email_autosend` flag (default off), not a setting. Email goes through
# incidents/notify_email.py: WATCH_DELIVERY_MODE local (outbox only) | django (EMAIL_BACKEND as well).
EMAIL_BACKEND = _env("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
NUDGE_ESCALATE_AFTER = int(_env("NUDGE_ESCALATE_AFTER", "2"))  # ADR-051 §2: unanswered T1 nudges before escalating
NUDGE_AI_PROVIDER = _env("NUDGE_AI_PROVIDER", "stub")  # stub | bedrock | conduct
# ADR-083: let feed webhooks reach private addresses (and plain http). Honoured only with DEBUG: local dev.
FEED_WEBHOOK_ALLOW_PRIVATE = _bool("FEED_WEBHOOK_ALLOW_PRIVATE", False)
WATCH_PROMETHEUS_URL = _env("WATCH_PROMETHEUS_URL", "http://localhost:9090")
WATCH_DIAGNOSTIC_TIMEOUT = int(_env("WATCH_DIAGNOSTIC_TIMEOUT", "10"))
STATIC_ROOT = BASE_DIR / "staticfiles"
# ADR-072: the image runs collectstatic at build time and WhiteNoise serves the result, compressed, from the
# app container. No manifest (hashed names): templates and tests then work without a collectstatic step.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"quiet_mode": {"()": "incidents.quiet_logging.QuietModeFilter"}},
    "handlers": {"console": {"class": "logging.StreamHandler",
                             "filters": ["quiet_mode"] if QUIET_LOGGING else []}},
    # With quiet logging on, every record reaches the filter, which applies the flag's level (ADR-088).
    "root": {"handlers": ["console"], "level": "DEBUG" if QUIET_LOGGING else _env("LOG_LEVEL", "INFO")},
}
