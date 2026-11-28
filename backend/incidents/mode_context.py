"""Every page knows the operating mode (ADR-053 §3): the race band and the mode switch read this."""
from . import modes


def operating_mode(request):
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    from .permissions import user_tier_rank
    return {"operating": modes.status(), "can_switch_mode": user_tier_rank(request.user) >= 1}
