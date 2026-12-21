"""`GET /api/feed/` — a feed subscriber reads its status updates (ADR-078). A plain view, not DRF:
the caller is a `wf_` feed principal, never a Django user, so no user authentication applies."""
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from . import apikeys, feed


def _bearer(request) -> str:
    header = request.headers.get("Authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


@require_GET
def feed_view(request):
    subscriber = apikeys.subscriber_for_feed_key(_bearer(request))
    if subscriber is None:
        response = JsonResponse({"error": "A valid feed key (Authorization: Bearer wf_…) is required."}, status=401)
        response["WWW-Authenticate"] = "Bearer"
        return response
    try:
        return JsonResponse(feed.updates_for(subscriber, request.GET.get("after"), request.GET.get("limit")))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
