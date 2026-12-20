"""Unit tests for the Step Functions client wrapper (ADR-001/007/010), with boto3
mocked — covers local-mode no-ops and the real-mode start/send paths."""
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from incidents import escalation


def _incident(**kw):
    kw.setdefault("current_task_token", "")
    return SimpleNamespace(id="11111111", current_tier="T1", **kw)


@pytest.mark.django_db
def test_start_escalation_local(settings):
    settings.ESCALATION_LOCAL_MODE = True
    arn = escalation.start_escalation(_incident())
    assert arn.startswith("local:execution:")


@pytest.mark.django_db
def test_start_escalation_real(settings):
    settings.ESCALATION_LOCAL_MODE = False
    settings.ESCALATION_STATE_MACHINE_ARN = "arn:aws:states:::stateMachine:Escalation"
    fake = mock.Mock()
    fake.start_execution.return_value = {"executionArn": "arn:exec:1"}
    with mock.patch.object(escalation.boto3, "client", return_value=fake):
        arn = escalation.start_escalation(_incident())
    assert arn == "arn:exec:1"
    sent = json.loads(fake.start_execution.call_args.kwargs["input"])
    assert sent == {"caseId": "11111111", "tier": "T1", "slaSeconds": 900}  # T1's catalog value (#77)


def test_client_uses_endpoint_url_and_unsigned_for_sfn_local(settings):
    settings.ESCALATION_ENDPOINT_URL = "http://localhost:8083"
    with mock.patch.object(escalation.boto3, "client") as client:
        escalation._client()
    kwargs = client.call_args.kwargs
    assert kwargs["endpoint_url"] == "http://localhost:8083"
    # Unsigned requests — no long-term credentials.
    assert kwargs["config"].signature_version == escalation.UNSIGNED
    assert "aws_access_key_id" not in kwargs


def test_send_outcome_local_noop(settings):
    settings.ESCALATION_LOCAL_MODE = True
    escalation.send_outcome(_incident(current_task_token="tok"), "ESCALATE", actor="9")


def test_send_outcome_no_token_noop(settings):
    settings.ESCALATION_LOCAL_MODE = False
    assert escalation.send_outcome(_incident(current_task_token=""), "ESCALATE", actor="9") is False


def test_send_outcome_real_calls_send_task_success(settings):
    settings.ESCALATION_LOCAL_MODE = False
    fake = mock.Mock()
    with mock.patch.object(escalation.boto3, "client", return_value=fake):
        escalation.send_outcome(_incident(current_task_token="tok"), "RESOLVE", actor="42")
    fake.send_task_success.assert_called_once()
    assert '"actor": "42"' in fake.send_task_success.call_args.kwargs["output"]


@pytest.mark.parametrize("gone", ["TaskDoesNotExist", "TaskTimedOut", "InvalidToken"])
def test_send_outcome_swallows_a_token_that_is_no_longer_waiting(settings, gone):
    """Consumed, timed out first, or from an old execution: the case moved on; a no-op (F-084)."""
    settings.ESCALATION_LOCAL_MODE = False
    fake = mock.Mock()
    for name in ("TaskDoesNotExist", "TaskTimedOut", "InvalidToken"):
        setattr(fake.exceptions, name, type(name, (Exception,), {}))
    fake.send_task_success.side_effect = getattr(fake.exceptions, gone)()
    with mock.patch.object(escalation.boto3, "client", return_value=fake):
        escalation.send_outcome(_incident(current_task_token="tok"), "RESOLVE", actor="9")


@pytest.mark.parametrize("status, ended", [("RUNNING", False), ("FAILED", True), ("ABORTED", True),
                                           ("TIMED_OUT", True), ("SUCCEEDED", True)])
def test_execution_ended_asks_step_functions(settings, status, ended):
    settings.ESCALATION_LOCAL_MODE = False
    fake = mock.Mock()
    fake.describe_execution.return_value = {"status": status}
    with mock.patch.object(escalation.boto3, "client", return_value=fake):
        assert escalation.execution_ended(_incident(escalation_execution_arn="arn:aws:states:x")) is ended


def test_execution_ended_is_false_when_it_cant_tell(settings):
    """Locally, with no execution, or when Step Functions can't be asked: refuse rather than guess."""
    assert escalation.execution_ended(_incident(escalation_execution_arn="arn:aws:states:x")) is False
    settings.ESCALATION_LOCAL_MODE = False
    assert escalation.execution_ended(_incident(escalation_execution_arn="")) is False
    assert escalation.execution_ended(_incident(escalation_execution_arn="local:execution:1")) is False
    fake = mock.Mock()
    fake.describe_execution.side_effect = RuntimeError("AccessDenied")
    with mock.patch.object(escalation.boto3, "client", return_value=fake):
        assert escalation.execution_ended(_incident(escalation_execution_arn="arn:aws:states:x")) is False
