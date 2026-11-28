"""Every page knows the operating mode (ADR-053 §3) and any maintenance in effect (ADR-064): the
race band, the maintenance strip and the mode switch read this. Maintenance is a separate, scoped
object, not a third mode; it shares the strip area so both are visible at a glance."""
from . import maintenance, modes


def operating_mode(request):
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    from .permissions import user_tier_rank
    rank = user_tier_rank(request.user)
    return {"operating": modes.status(), "can_switch_mode": rank >= 1,
            "maintenance_now": list(maintenance.in_effect()), "can_plan_maintenance": rank >= 0}
