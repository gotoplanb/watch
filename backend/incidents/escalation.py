"""
Step Functions client wrapper (ADR-001 / ADR-007).

ASL orchestrates and owns timing; Python decides. This module is the app-tier side
of the contract:
  - start_escalation(): one Standard execution per case when it reaches the incident stage.
  - send_outcome(): consume the current tier's task token with an outcome
    (ESCALATE / RESOLVE). ACK does NOT come here — ack is Postgres-only and never
    consumes the token (ADR-007).

In ESCALATION_LOCAL_MODE the calls are logged no-ops so the app runs without AWS
(or against Step Functions Local). Real AWS calls go through boto3.
"""
import json
import logging

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from django.conf import settings

logger = logging.getLogger(__name__)

# Outcomes carried in SendTaskSuccess output; an ASL Choice routes on these.
OUTCOME_ESCALATE = "ESCALATE"
OUTCOME_RESOLVE = "RESOLVE"


def _client(endpoint_url: str | None = None):
    url = endpoint_url or settings.ESCALATION_ENDPOINT_URL
    kwargs = {"region_name": settings.AWS_REGION}
    if url:
        # Step Functions Local: explicit endpoint, unsigned requests (no credentials
        # needed — it doesn't validate signatures).
        kwargs.update(endpoint_url=url, config=Config(signature_version=UNSIGNED))
    return boto3.client("stepfunctions", **kwargs)


def start_escalation(case) -> str:
    """Start the per-case execution. Returns the execution ARN (or a local stub)."""
    from . import timers
    payload = {"caseId": str(case.id), "tier": case.current_tier,
               "slaSeconds": timers.seconds(f"tier_sla_{case.current_tier.lower()}")}
    if settings.ESCALATION_LOCAL_MODE or not settings.ESCALATION_STATE_MACHINE_ARN:
        arn = f"local:execution:{case.id}"
        logger.info("escalation.start (local) case=%s arn=%s", case.id, arn)
        return arn
    resp = _client().start_execution(
        stateMachineArn=settings.ESCALATION_STATE_MACHINE_ARN,
        name=f"case-{case.id}",
        input=json.dumps(payload),
    )
    return resp["executionArn"]


def send_outcome(case, outcome: str, actor: str = "", reason: str = "") -> bool:
    """
    Advance the case's current tier via SendTaskSuccess, carrying the outcome
    (ESCALATE / RESOLVE), the acting user, and their stated reason. The commit Lambda then
    writes the Transition with that actor + reason (ADR-001/007) — the API itself writes no
    state here. (The Lambda already consumed `reason`; only this hop used to drop it — ADR-041.)

    Idempotent: a token that is no longer the waiting one (already consumed: TaskDoesNotExist; the
    tier timed out first: TaskTimedOut; malformed or from an old execution: InvalidToken) means the
    case moved on before this action landed, which we treat as a no-op (ADR-007, F-084).
    Returns False then, or when no token is stored (the engine is between tiers); True otherwise
    (locally, always True: services checks the tier itself).
    """
    token = case.current_task_token
    if settings.ESCALATION_LOCAL_MODE:
        logger.info(
            "escalation.send_outcome (local) case=%s outcome=%s", case.id, outcome
        )
        return True
    if not token:
        # Between tiers: the commit cleared the last token and record_token hasn't stored the next.
        # Nothing holds the case to send to, so the action can't land; say so (F-084).
        logger.warning("escalation.send_outcome no waiting token case=%s", case.id)
        return False
    client = _client()
    try:
        client.send_task_success(
            taskToken=token,
            output=json.dumps({"outcome": outcome, "actor": actor, "reason": reason}),
        )
    except (client.exceptions.TaskDoesNotExist, client.exceptions.TaskTimedOut, client.exceptions.InvalidToken):
        logger.warning("escalation.send_outcome token no longer waiting case=%s", case.id)
        return False
    return True


def execution_ended(case) -> bool:
    """True when the case's execution exists and is no longer RUNNING: it failed (EscalationExhausted),
    timed out or was aborted without resolving the case, so no task will ever take its token again
    (F-084). Locally, or if Step Functions can't be asked, False: the caller refuses rather than guesses."""
    arn = case.escalation_execution_arn
    if settings.ESCALATION_LOCAL_MODE or not arn or arn.startswith("local:"):
        return False
    try:
        status = _client().describe_execution(executionArn=arn)["status"]
    except Exception as exc:  # AccessDenied, throttling, a deleted execution: don't act on a guess
        logger.warning("escalation.execution_ended unknown case=%s error=%s", case.id, type(exc).__name__)
        return False
    return status != "RUNNING"
