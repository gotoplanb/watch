"""
API views (spec §4.3): intake, checks, environment ops and the public status-page reports. The
case API itself (`/api/cases/`, ADR-069) lives in `assessment_api.CaseViewSet`.
"""
import hashlib
import hmac
import re

from django.conf import settings
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from . import checks
from .authentication import ApiKeyAuthentication
from .intake import open_incident
from .models import CheckSource, CheckSubjectKind, Digest, EnvStatus
from .serializers import (
    DigestIngestSerializer,
    DigestReadSerializer,
    EnvStatusReadSerializer,
    IntakeSerializer,
    PublicCheckSerializer,
    PublicIncidentSerializer,
    SessionCheckSerializer,
)

_ENV_RE = re.compile(r"^[a-z0-9-]+$")  # ADR-028 environment label


class IntakeWebhookView(APIView):
    """
    Intake (ADR-002 / ADR-009). Machine-to-machine; authenticated by a shared secret
    header, NOT a user session (ADR-008). In production this path is fronted by API
    Gateway + SQS; this endpoint is the consumer's create logic, also used by the
    local `consume_intake` command.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]

    def post(self, request):
        secret = request.headers.get("X-Watch-Webhook-Secret", "")
        if not settings.INTAKE_WEBHOOK_SECRET or not hmac.compare_digest(
            secret, settings.INTAKE_WEBHOOK_SECRET
        ):
            return Response({"detail": "Invalid webhook secret."},
                            status=status.HTTP_401_UNAUTHORIZED)

        s = IntakeSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data

        case, created = open_incident(
            source=d["source"],
            payload=d["payload"],
            title=d["title"],
            source_event_id=d["source_event_id"] or None,
        )
        return Response(
            {"id": str(case.id), "number": case.number, "created": created,
             "stage": case.stage, "current_tier": case.current_tier, "title": case.title},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class ManualSessionCheckView(APIView):
    """`POST /api/checks/session/ {"session_id"} | {"user_id"}`: a person runs a Session Check (ADR-022),
    the same as MCP run_session_check and `wt check` (ADR-080). Session or bearer auth, like the API."""

    def post(self, request):
        try:
            return Response(checks.manual_json(str(request.data.get("session_id", "")),
                                               str(request.data.get("user_id", ""))))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class SessionCheckWebhookView(APIView):
    """Inbound Session Check (ADR-022). M2M shared-secret auth (like intake, ADR-008), separate from
    human sessions. Creates a SessionCheck and, in local mode, runs it synchronously; the cloud path
    enqueues to SQS and a worker calls the same `checks` service."""

    authentication_classes: list = []
    permission_classes = [AllowAny]

    def post(self, request):
        secret = request.headers.get("X-Watch-Webhook-Secret", "")
        if not settings.CHECKS_WEBHOOK_SECRET or not hmac.compare_digest(
            secret, settings.CHECKS_WEBHOOK_SECRET
        ):
            return Response({"detail": "Invalid webhook secret."},
                            status=status.HTTP_401_UNAUTHORIZED)

        s = SessionCheckSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        check = checks.create_and_run(
            subject_kind=d["subject_kind"],
            subject_raw=d["subject"],
            window_from=d["window_from"],
            window_to=d["window_to"],
            source=d["source"],
        )
        return Response(
            {
                "id": str(check.id),
                "status": check.status,
                "verdict": check.verdict,
                "error_spans": check.error_spans.count(),
            },
            status=status.HTTP_201_CREATED,
        )


class _PublicReportThrottle(SimpleRateThrottle):
    """Per-IP limiter for the anonymous report endpoints (ADR-027). Fixed scope (not
    ScopedRateThrottle, which pulls its scope off the view's `throttle_scope`); rate from
    DEFAULT_THROTTLE_RATES['public_report']. Preflights return no key, so they aren't counted."""

    scope = "public_report"

    def get_cache_key(self, request, view):
        if request.method == "OPTIONS":
            return None  # don't spend the budget on CORS preflights
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class _PublicCORSMixin:
    """Minimal CORS for the anonymous status-page write endpoints — mirrors the GET status view's
    single-origin allowance (ADR-011 / ADR-027) and answers the JSON-POST preflight. No credentials;
    DRF's built-in `options()` handles the preflight and this stamps the headers onto it."""

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        origin = settings.STATUS_PAGE_CORS_ORIGIN
        response["Access-Control-Allow-Origin"] = origin
        response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        response["Access-Control-Allow-Headers"] = "Content-Type"
        if origin != "*":
            response["Vary"] = "Origin"
        return response


class ReportIncidentView(_PublicCORSMixin, APIView):
    """Public, unauthenticated incident report from the status-page form (ADR-027). Unlike the M2M
    intake webhook (ADR-008), there is NO shared secret — the abuse surface is bounded by a per-IP
    throttle and the serializer's length caps. Creates a real incident (source=status-page) and,
    like intake, starts one escalation execution."""

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [_PublicReportThrottle]

    def post(self, request):
        s = PublicIncidentSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        case, created = open_incident(
            source="status-page",
            payload={"detail": d["detail"], "reporter": "public"},
            title=d["title"],
            source_event_id=None,
        )
        return Response(
            {"id": str(case.id), "created": created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class ReportCheckView(_PublicCORSMixin, APIView):
    """Public Session Check submission from the status-page form (ADR-027). A visitor reports their
    own non-secret session correlation id; we enqueue a check (source=self_report). The verdict is
    for the on-call, not the anonymous submitter, so we return only an id/status acknowledgement."""

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [_PublicReportThrottle]

    def post(self, request):
        s = PublicCheckSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        check = checks.create_and_run(
            subject_kind=CheckSubjectKind.SESSION,
            subject_raw=s.validated_data["session"].lower(),
            source=CheckSource.SELF_REPORT,
        )
        return Response(
            {"id": str(check.id), "status": check.status},
            status=status.HTTP_201_CREATED,
        )


class WebhookEchoView(APIView):
    """Loopback receiver for Watch's OWN outbound webhooks (ADR-023) — a self-contained, signature-
    verifying target so the outbound path is testable locally + on staging (the E2E dogfood). Verifies
    X-Watch-Signature against WEBHOOK_ECHO_SECRET; 200 if valid, 401 if not. Not a partner endpoint."""

    authentication_classes: list = []
    permission_classes = [AllowAny]

    def post(self, request):
        secret = settings.WEBHOOK_ECHO_SECRET
        signature = request.headers.get("X-Watch-Signature", "")
        expected = (
            "sha256=" + hmac.new(secret.encode(), request.body, hashlib.sha256).hexdigest()
            if secret else ""
        )
        if not secret or not hmac.compare_digest(signature, expected):
            return Response({"detail": "bad signature"}, status=status.HTTP_401_UNAUTHORIZED)
        return Response({"received": request.headers.get("X-Watch-Event", "")})


# --- Per-environment ops status + digests (ADR-028 / ADR-029) --------------------------------------
class _OpsIngestView(APIView):
    """Base for the ops ingest POSTs. Auth is a per-user API key (ADR-029) via ApiKeyAuthentication, so
    `request.user` is the poster and each row is attributed. env comes from the URL; body per-subclass."""

    authentication_classes = [ApiKeyAuthentication]
    permission_classes = [IsAuthenticated]

    def _bad_env(self, env):
        if not _ENV_RE.match(env or ""):
            return Response({"detail": "Invalid environment label."}, status=status.HTTP_400_BAD_REQUEST)
        return None


class EnvStatusIngestView(_OpsIngestView):
    """Ops status ingest (ADR-028). The request body is arbitrary JSON, stored VERBATIM as the status
    payload — no schema; the posted JSON itself defines the display groupings."""

    def post(self, request, env):
        if (bad := self._bad_env(env)) is not None:
            return bad
        payload = request.data
        if not isinstance(payload, (dict, list)) or payload in ({}, []):
            return Response({"detail": "Body must be a non-empty JSON object or array."},
                            status=status.HTTP_400_BAD_REQUEST)
        s = EnvStatus.objects.create(environment=env, payload=payload, posted_by=request.user)
        return Response({"id": str(s.id), "environment": env, "created_at": s.created_at},
                        status=status.HTTP_201_CREATED)


class DigestIngestView(_OpsIngestView):
    """Per-env digest ingest (ADR-028). `special` = the 'speci' ad-hoc incident digest flag."""

    def post(self, request, env):
        if (bad := self._bad_env(env)) is not None:
            return bad
        s = DigestIngestSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = Digest.objects.create(environment=env, posted_by=request.user, **s.validated_data)
        return Response({"id": str(d.id), "environment": env, "special": d.special, "created_at": d.created_at},
                        status=status.HTTP_201_CREATED)


class EnvStatusReadView(APIView):
    """Latest ops status for an env — session-auth (DRF default). The /ui renders from the ORM; this
    is the JSON read for API consumers / tooling verification."""

    def get(self, request, env):
        data = env_status_json(env)
        if data is None:
            return Response({"detail": "No status for this environment."}, status=status.HTTP_404_NOT_FOUND)
        return Response(data)


class DigestListView(APIView):
    """Per-env digest history — session-auth; optional ?special=true|false filter."""

    def get(self, request, env):
        return Response(env_digests_json(env, request.query_params.get("special")))


def env_status_json(env) -> dict | None:
    """An environment's latest ops status for any interface (API, MCP, wt env), or None."""
    s = EnvStatus.objects.filter(environment=env).first()  # Meta ordering: newest first
    return EnvStatusReadSerializer(s).data if s else None


def env_digests_json(env, special=None) -> list[dict]:
    """An environment's digest history for any interface; special true/false narrows it."""
    qs = Digest.objects.filter(environment=env)
    if special in ("true", "1", True):
        qs = qs.filter(special=True)
    elif special in ("false", "0", False):
        qs = qs.filter(special=False)
    return list(DigestReadSerializer(qs[:50], many=True).data)
