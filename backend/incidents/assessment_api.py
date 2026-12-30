import hmac
import uuid

from django.conf import settings
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ParseError
from rest_framework.parsers import BaseParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import adapters, assessments, automation, email_intake, heartbeats, operations_api, services
from .api_common import NumberLookupMixin, filtered
from .assessment_forms import SignalForm
from .models import OPEN_STAGES, Case, MaintenanceWindow, MonitoredSource, StatusPage
from .permissions import can_act_on, user_tier_rank
from .serializers import ActionSerializer, CaseSerializer, ReviewSerializer


def _secret_denied(request):
    """The intake shared-secret check (ADR-008: machine-to-machine, not a user session)."""
    secret = request.headers.get("X-Watch-Webhook-Secret", "")
    if settings.INTAKE_WEBHOOK_SECRET and hmac.compare_digest(secret, settings.INTAKE_WEBHOOK_SECRET):
        return None
    return Response({"detail": "Invalid webhook secret."}, status=status.HTTP_401_UNAUTHORIZED)


def routed_response(rows, **extra):
    """What happened to a signal: created / attached / correlated / duplicate / nothing open."""
    hows = {routed.how for routed in rows}
    if "created" in hows:
        outcome = "created"
    elif rows:
        outcome = next(iter(hows)) if len(hows) == 1 else "attached"
    else:
        outcome = "nothing open"  # a recovery for a condition no assessment is working
    return Response({"outcome": outcome, **extra,
                     "cases": [{**CaseSerializer(routed[0]).data, "created": routed[1],
                                      "how": routed.how} for routed in rows]},
                    status=201 if outcome == "created" else 200)


class SignalSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=512)
    source = serializers.CharField(max_length=128)
    signal = serializers.CharField(max_length=10000)
    customer = serializers.CharField(max_length=128, required=False, default="", allow_blank=True)
    service = serializers.CharField(max_length=128, required=False, default="", allow_blank=True)
    supplier = serializers.CharField(max_length=128, required=False, default="", allow_blank=True)
    source_event_id = serializers.CharField(max_length=256, required=False, allow_blank=True)
    signal_at = serializers.DateTimeField(required=False)
    payload = serializers.JSONField(required=False, default=dict)
    # ADR-059: the condition's stable id at the source, and whether it is active or has recovered.
    correlation_key = serializers.CharField(max_length=256, required=False, default="", allow_blank=True)
    state = serializers.ChoiceField(choices=["active", "resolved"], required=False, default="active")
    # ADR-060: a status page the signal cites; recorded, and screenshotted if its host is allow-listed.
    evidence_url = serializers.URLField(max_length=2000, required=False, default="", allow_blank=True)

    def validate_payload(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Use a JSON object for the source payload.")
        return value


class CaseViewSet(NumberLookupMixin, viewsets.ReadOnlyModelViewSet):
    """`/api/cases/`: every case at every stage (ADR-069), addressed by CASE-0000-0042 (or CASE-42) or id. The
    incident actions (ack/escalate/resolve) are tier-guarded (ADR-008) with an optimistic
    expected-tier check (ADR-007); everything else goes through the workspace actions."""

    queryset = Case.objects.select_related("assignee").prefetch_related("transitions").order_by("-created_at")
    serializer_class = CaseSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        if self.action == "list":
            params = self.request.query_params.copy()
            if params.get("stage", "").lower() == "open":  # assessing or an open incident
                qs = qs.filter(stage__in=OPEN_STAGES)
                params.pop("stage")
            qs = filtered(qs, params, ("stage", "current_tier", "assessment_status", "outcome"))
        return qs

    def _act(self, request, name):
        case = self.get_object()
        data = ActionSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        if not can_act_on(request.user, case):
            return Response({"detail": "You must hold the case's current tier role or higher to act on it."},
                            status=status.HTTP_403_FORBIDDEN)
        try:
            case = services.act(case, name, actor=str(request.user.pk), reason=data.validated_data["reason"],
                                expected_tier=data.validated_data.get("expected_tier"))
        except services.ActionError as exc:
            return Response({"detail": str(exc)}, status=exc.status)
        return Response(CaseSerializer(case).data)

    @action(detail=True, methods=["post"])
    def ack(self, request, pk=None):
        return self._act(request, "ack")

    @action(detail=True, methods=["post"])
    def escalate(self, request, pk=None):
        return self._act(request, "escalate")

    @action(detail=True, methods=["post"])
    def resolve(self, request, pk=None):
        return self._act(request, "resolve")

    @action(detail=True, methods=["post"])
    def review(self, request, pk=None):
        """Mark or clear the case for review (ADR-069 §4): `{"needed": true, "reason": "…"}`."""
        case = self.get_object()
        data = ReviewSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            case = services.set_review(case.pk, user=request.user, needed=data.validated_data["needed"],
                                       reason=data.validated_data["reason"])
        except PermissionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(CaseSerializer(case).data)

    def create(self, request):
        """A responder opens a case by hand, as /ui/assessments/new/ does (owned by them)."""
        if user_tier_rank(request.user) < 0:
            return Response({"detail": "A responder role is required to open cases."},
                            status=status.HTTP_403_FORBIDDEN)
        data = {"source": "operator", "source_event_id": str(uuid.uuid4()), **request.data}
        form = SignalForm(data)
        if not form.is_valid():
            return Response({"detail": "Check the fields.", "errors": form.errors.get_json_data()},
                            status=status.HTTP_400_BAD_REQUEST)
        fields = {**form.cleaned_data, "source_event_id": str(form.cleaned_data["source_event_id"])}
        assessment, created = assessments.receive(**fields, actor=request.user.username,
                                                  assignee=request.user)
        if created:
            automation.schedule(assessment)
        return Response({**CaseSerializer(assessment).data, "created": created},
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        return Response(operations_api.events_json(self.get_object().history.order_by("pk")))

    @action(detail=True, methods=["post"], url_path=r"actions/(?P<name>[a-z_]+)")
    def actions(self, request, pk=None, name=None):
        """Any workspace action: comment, evidence, conclusion, monitor, no_issue, promote, email,
        operation, attachment, query, engage, curate, rca, remediation, context, claim, retry_*."""
        return operations_api.run_action(request, self.get_object(), name)

    @action(detail=True, methods=["get", "post"])
    def links(self, request, pk=None):
        """GET the case's links; POST `{"other": "CASE-…|PRB-…", "kind": "relates_to"}` to add one (ADR-080:
        the same as MCP link_cases and wt link)."""
        case = self.get_object()
        if request.method == "POST":
            target = services.record_for_number(str(request.data.get("other", "")))
            if target is None:
                return Response({"detail": f"No record {request.data.get('other')!r}."}, status=status.HTTP_404_NOT_FOUND)
            try:
                link, _ = services.link_records(case, target, kind=str(request.data.get("kind", "relates_to")),
                                                actor=request.user.username)
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            if link is None:
                return Response({"detail": "A record can't be linked to itself."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(services.links_json(case))

    @action(detail=True, methods=["get"])
    def communications(self, request, pk=None):
        rows = self.get_object().communications.prefetch_related("revisions").order_by("created_at")
        return Response([operations_api.communication_json(c) for c in rows])

    @action(detail=True, methods=["get"])
    def engagements(self, request, pk=None):
        rows = self.get_object().engagements.select_related(
            "target", "area", "requested_by", "acknowledged_by").order_by("paged_at")
        return Response([operations_api.engagement_json(e) for e in rows])

    @action(detail=True, methods=["get"])
    def remediations(self, request, pk=None):
        rows = self.get_object().remediations.select_related("owner").order_by("due_date")
        return Response([operations_api.remediation_json(t) for t in rows])

    @action(detail=True, methods=["get"])
    def rca(self, request, pk=None):
        return Response(operations_api.rca_json(self.get_object()))

    def _rca(self, request, step):
        """Run one RCA review step (#79) and answer with the RCA as it now stands, or the refusal."""
        from . import rca, rca_ai
        case = self.get_object()
        try:
            result = step(case, request.user)
        except rca.RcaBlocked as exc:
            return Response({"detail": str(exc), "blocking": exc.blocking}, status=status.HTTP_409_CONFLICT)
        except PermissionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except rca_ai.DraftError as exc:
            return Response({"detail": f"AI draft failed: {exc}"}, status=status.HTTP_502_BAD_GATEWAY)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        extra = result if isinstance(result, dict) else {}
        return Response({**extra, "rca": rca.state(case)})

    @action(detail=True, methods=["post"], url_path=r"rca/sections/(?P<key>[a-z_]+)")
    def rca_section(self, request, pk=None, key=None):
        """Write a section: `{"body": "…"}`."""
        from . import rca
        return self._rca(request, lambda c, u: rca.edit(c, key, user=u, body=str(request.data.get("body", ""))))

    @action(detail=True, methods=["post"], url_path=r"rca/sections/(?P<key>[a-z_]+)/comment")
    def rca_comment(self, request, pk=None, key=None):
        from . import rca
        return self._rca(request, lambda c, u: rca.comment(c, key, user=u, body=str(request.data.get("body", ""))))

    @action(detail=True, methods=["post"], url_path=r"rca/sections/(?P<key>[a-z_]+)/request-changes")
    def rca_request_changes(self, request, pk=None, key=None):
        from . import rca
        return self._rca(request, lambda c, u: rca.request_changes(c, key, user=u, body=str(request.data.get("body", ""))))

    @action(detail=True, methods=["post"], url_path="rca/draft")
    def rca_draft(self, request, pk=None):
        """Ask the AI to draft every empty section; drafts wait to be applied."""
        from . import rca
        return self._rca(request, lambda c, u: {"drafted": rca.draft(c, user=u)})

    @action(detail=True, methods=["post"], url_path="rca/apply")
    def rca_apply(self, request, pk=None):
        """Apply AI drafts: `{"sections": ["summary", …]}` or `"all"` (the default)."""
        from . import rca
        return self._rca(request, lambda c, u: rca.apply(c, request.data.get("sections", "all"), user=u))

    @action(detail=True, methods=["post"], url_path="rca/approve")
    def rca_approve(self, request, pk=None):
        """T3 approves: `{"sections": […]}` or `"all"`; the reply lists what was skipped and why."""
        from . import rca
        return self._rca(request, lambda c, u: rca.approve(c, request.data.get("sections", "all"), user=u))

    @action(detail=True, methods=["post"], url_path="rca/send")
    def rca_send(self, request, pk=None):
        from . import rca
        return self._rca(request, lambda c, u: rca.send_to_t3(c, user=u))

    @action(detail=True, methods=["post"], url_path="rca/finalize")
    def rca_finalize(self, request, pk=None):
        """T3 only; 409 lists the sections that aren't approved yet."""
        from . import rca
        return self._rca(request, lambda c, u: rca.finalize(c, user=u))

    @action(detail=True, methods=["post"], url_path="rca/legal-clearance")
    def rca_legal_clearance(self, request, pk=None):
        from . import rca
        return self._rca(request, lambda c, u: rca.clear_legal(c, user=u, note=str(request.data.get("note", ""))))

    @action(detail=True, methods=["get"], url_path="escalation-record")
    def escalation_record(self, request, pk=None):
        """ADR-050: every tier exit with timing measured, the triage decisions, and any grades."""
        from . import grading
        return Response(grading.record(self.get_object()))

    @action(detail=True, methods=["post"], url_path="escalation-grades")
    def escalation_grades(self, request, pk=None):
        """Record an agreed judgment grade: `{"subject": "escalation"|"triage"|"answer", "subject_id", "grade",
        "justification", "assisted_by"}`. T2 or T3, once resolved."""
        from . import grading
        case = self.get_object()
        data = request.data
        try:
            grading.record_grade(case, user=request.user, subject=str(data.get("subject", "")),
                                 subject_id=data.get("subject_id"), grade=str(data.get("grade", "")),
                                 justification=str(data.get("justification", "")),
                                 assisted_by=str(data.get("assisted_by", "")))
        except PermissionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(grading.record(case), status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"], url_path="rca/export")
    def rca_export(self, request, pk=None):
        """The RCA as a PDF: `?version=internal` (default) or `external` (final + legal clearance)."""
        from django.http import HttpResponse

        from . import rca
        case = self.get_object()
        try:
            filename, pdf = rca.export(case, request.query_params.get("version", "internal"), user=request.user)
        except rca.RcaBlocked as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except PermissionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class AssessmentIntakeView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        if (denied := _secret_denied(request)) is not None:
            return denied
        serializer = SignalSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        data.pop("state")  # correlation is the routing path's job (signals/intake); this opens one
        data.pop("evidence_url")
        assessment, created = assessments.receive(**data)
        if created:
            automation.schedule(assessment)
        return Response({**CaseSerializer(assessment).data, "created": created},
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class SignalIntakeView(AssessmentIntakeView):
    def post(self, request):
        if (denied := _secret_denied(request)) is not None:
            return denied
        serializer = SignalSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return routed_response(automation.receive_signal(**serializer.validated_data))


class RawEmailParser(BaseParser):
    """`message/rfc822` bodies arrive as bytes. Read straight from the stream, so the email's own
    size cap applies instead of DATA_UPLOAD_MAX_MEMORY_SIZE (attachments can reach 8 × 5 MB)."""
    media_type = "message/rfc822"
    max_bytes = 45 * 1024 * 1024

    def parse(self, stream, media_type=None, parser_context=None):
        raw = stream.read(self.max_bytes + 1) if stream else b""
        if len(raw) > self.max_bytes:
            raise ParseError("Email is larger than 45 MB.")
        return raw


class EmailIntakeView(APIView):
    """Inbound email (ADR-058): the raw message as `message/rfc822`, behind the intake secret. The SES
    receipt Lambda posts here in the cloud; `wt email-in` does locally."""
    authentication_classes = []
    permission_classes = [AllowAny]
    parser_classes = [RawEmailParser]

    def post(self, request):
        if (denied := _secret_denied(request)) is not None:
            return denied
        if not isinstance(request.data, bytes) or not request.data.strip():
            return Response({"detail": "Send the raw message as message/rfc822."},
                            status=status.HTTP_400_BAD_REQUEST)
        result = email_intake.receive(request.data)
        created = any(c for _, c in result.assessments)
        return Response({
            "outcome": result.outcome, "reason": result.reason,
            "cases": [{**CaseSerializer(row).data, "created": c} for row, c in result.assessments],
        }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class HeartbeatView(APIView):
    """A monitoring source's sign of life (ADR-062): GET or POST /api/heartbeats/<token>. The token
    is the credential, so a monitor that can only poll a URL (Uptime Robot) can call it."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def _beat(self, request, token):
        source = MonitoredSource.objects.filter(token=token, active=True).first()
        if source is None:
            return Response({"detail": "Unknown heartbeat."}, status=status.HTTP_404_NOT_FOUND)
        heartbeats.seen(source.name, via="heartbeat")
        return Response({"source": source.name, "ok": True})

    def get(self, request, token):
        return self._beat(request, token)

    def post(self, request, token):
        return self._beat(request, token)


class HeartbeatListView(APIView):
    """Which monitoring sources are watched for silence, and their state (`wt heartbeats`)."""

    def get(self, request):
        return Response(heartbeats_json())


def heartbeats_json() -> list[dict]:
    """Watched sources and their state, as every interface returns them (API, MCP, wt heartbeats)."""
    iso = lambda value: value.isoformat() if value else None  # noqa: E731
    return [{"name": s.name, "max_silence_minutes": s.max_silence_minutes,
             "last_seen_at": iso(s.last_seen_at), "silent_since": iso(s.silent_since),
             "state": "silent" if s.silent_since else ("waiting" if not s.last_seen_at else "ok")}
            for s in MonitoredSource.objects.filter(active=True).order_by("name")]


# --- vendor adapters (ADR-065) --------------------------------------------------------------------

def _adapter_denied(request):
    """The intake secret, as our header or as `Authorization: Bearer` (Alertmanager and Grafana
    can only send the latter)."""
    auth = request.headers.get("Authorization", "")
    secret = request.headers.get("X-Watch-Webhook-Secret", "") or auth.removeprefix("Bearer ").strip()
    if settings.INTAKE_WEBHOOK_SECRET and hmac.compare_digest(secret, settings.INTAKE_WEBHOOK_SECRET):
        return None
    return Response({"detail": "Invalid webhook secret."}, status=status.HTTP_401_UNAUTHORIZED)


def _payload(request) -> dict:
    data = request.data
    if hasattr(data, "lists"):  # form-encoded (Uptime Robot without "Send as JSON")
        return dict(data.items())
    if isinstance(data, dict):
        return data
    return {}


def _adapted(build):
    try:
        return build(), None
    except adapters.AdapterError as exc:
        return None, Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class UptimeRobotView(APIView):
    """Uptime Robot's alert webhook. Scope comes from the URL: ?supplier=Square&service=checkout."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        if (denied := _adapter_denied(request)) is not None:
            return denied
        signal, error = _adapted(lambda: adapters.uptimerobot(_payload(request), request.query_params))
        return error or routed_response(automation.receive_signal(**signal))


class AlertmanagerView(APIView):
    """Prometheus Alertmanager / Grafana webhook: one signal per alert."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        if (denied := _adapter_denied(request)) is not None:
            return denied
        signals, error = _adapted(lambda: adapters.alertmanager(_payload(request)))
        if error:
            return error
        return routed_response([row for signal in signals for row in automation.receive_signal(**signal)])


class SumoView(APIView):
    """The first step of a Sumo Logic automation playbook (ADR-073). Answers at once, before any
    assessment runs: the playbook ends on this answer, and only pages IRM itself (its dead man's
    switch) if Watch doesn't answer or errors. Each case carries its `page_group`, the IRM alert uid
    Watch pages with and the playbook's dead-man step should use."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        if (denied := _adapter_denied(request)) is not None:
            return denied
        signal, error = _adapted(lambda: adapters.sumo(_payload(request)))
        if error:
            return error
        response = routed_response(automation.receive_signal(**signal))
        from .models import Case
        for item in response.data["cases"]:
            case = Case.objects.get(pk=item["id"])
            item["page_group"] = services.page_group(case, "T1")
            item["url"] = f"{settings.WATCH_PUBLIC_BASE_URL.rstrip('/')}/ui/cases/{case.pk}/"
        return response


class StatuspageView(APIView):
    """Atlassian Statuspage subscriber webhook. Statuspage can't send headers, so the token in the
    URL (one per allow-listed status page) is the credential and names the supplier."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, token):
        page = StatusPage.objects.filter(webhook_token=token, active=True).first()
        if page is None:
            return Response({"detail": "Unknown status page webhook."}, status=status.HTTP_404_NOT_FOUND)
        result, error = _adapted(lambda: adapters.statuspage(_payload(request), page))
        if error:
            return error
        if isinstance(result, MaintenanceWindow):
            return Response({"outcome": "maintenance window", "window": {
                "id": result.pk, "supplier": result.supplier, "starts_at": result.starts_at,
                "ends_at": result.ends_at, "reason": result.reason}}, status=status.HTTP_200_OK)
        return routed_response(automation.receive_signal(**result))
