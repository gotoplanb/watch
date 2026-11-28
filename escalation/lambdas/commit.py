"""
commit Lambda (ADR-001 / ADR-007).

The single writer of lifecycle transitions when the real engine runs. Invoked on a
decided edge — manual escalate/resolve (actor = user, from the SendTaskSuccess output)
or an SLA timeout (actor = system:auto-escalation). Delegates to the shared, idempotent
`incidents.services` decision functions, so manual and automatic transitions write the
SAME record shape (spec §3) and retries are safe (ADR-001).
"""
import _bootstrap

SYSTEM_ACTOR = "system:auto-escalation"


def handler(event, context=None):
    _bootstrap.setup_django()
    from incidents import services

    action = event["action"]
    actor = event.get("actor") or SYSTEM_ACTOR
    case_id = event["caseId"]
    reason = event.get("reason", "")

    if action == "ESCALATE":
        case = services.escalate(case_id, actor=actor, reason=reason)
    elif action == "RESOLVE":
        case = services.resolve(case_id, actor=actor, reason=reason)
    else:
        raise ValueError(f"unknown commit action: {action!r}")

    return {
        "committed": action,
        "caseId": case_id,
        "stage": case.stage,
        "tier": case.current_tier,
    }
