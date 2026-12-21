"""The feed subscriber's API (ADR-078/079). The caller is a `wf_` feed principal, never a Django user:
the views take no user authentication, so neither sessions nor session CSRF apply (the writes are DRF
views with no authentication classes, which DRF never CSRF-checks).

    GET  /api/feed/?after=<cursor>   the updates sent to this feed
    POST /api/feed/answers/          {"request_id", "verdict", "details"}: answer a verification request
    POST /api/feed/messages/         {"case", "body"}: a message on a case sent to this feed
"""
from django.http import JsonResponse
from django.views.decorators.http import require_GET
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny

from . import apikeys, feed


def _bearer(request) -> str:
    header = request.headers.get("Authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


def _unauthorized():
    response = JsonResponse({"error": "A valid feed key (Authorization: Bearer wf_…) is required."}, status=401)
    response["WWW-Authenticate"] = "Bearer"
    return response


def _reply_json(reply) -> dict:
    return {"id": reply.pk, "case": reply.case.number, "kind": reply.kind, "verify": reply.verify,
            "verdict": reply.verdict, "body": reply.body, "at": reply.created_at.isoformat()}


@require_GET
def feed_view(request):
    subscriber = apikeys.subscriber_for_feed_key(_bearer(request))
    if subscriber is None:
        return _unauthorized()
    try:
        return JsonResponse(feed.updates_for(subscriber, request.GET.get("after"), request.GET.get("limit")))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)


def _write(request, act):
    subscriber = apikeys.subscriber_for_feed_key(_bearer(request))
    if subscriber is None:
        return _unauthorized()
    try:
        data = request.data  # DRF parses the JSON; malformed JSON is its own 400
        if not isinstance(data, dict):
            raise ValueError("Send a JSON object.")
        return JsonResponse(_reply_json(act(subscriber, data)), status=201)
    except LookupError as exc:
        return JsonResponse({"error": str(exc)}, status=404)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])  # the wf_ key is checked in _write
def answers_view(request):
    return _write(request, lambda sub, d: feed.answer(sub, d.get("request_id", ""), d.get("verdict", ""),
                                                      d.get("details", "")))


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])  # the wf_ key is checked in _write
def messages_view(request):
    return _write(request, lambda sub, d: feed.message(sub, d.get("case", ""), d.get("body", "")))
