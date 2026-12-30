"""Telemetry quiet mode, lifted during a case (ADR-088, F-092): per-service flags in AppConfig or
LaunchDarkly (here the local stand-in, run in a thread), lifted while the case is open and restored after."""
import importlib.util
import io
import json
import logging
import threading
from datetime import timedelta
from pathlib import Path

import pytest
import requests
from botocore.stub import Stubber
from django.contrib.auth.models import Group, User
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from incidents import cadence, flags, mcp_server, quiet, quiet_logging, quiet_providers
from incidents.assessments import append
from incidents.models import Case, QuietFlag, TelemetryLift
from incidents.tests.factories import make_incident

pytestmark = pytest.mark.django_db

STANDIN = Path(__file__).resolve().parents[3] / "local" / "launchdarkly-standin" / "standin.py"


def _load_standin():
    spec = importlib.util.spec_from_file_location("launchdarkly_standin", STANDIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


standin = _load_standin()
LEVELS = [{"value": v} for v in ("warn", "info", "debug")]


@pytest.fixture(autouse=True)
def on(settings, tmp_path):
    settings.ESCALATION_LOCAL_MODE = True
    settings.QUIET_APPCONFIG_MODE = "file"
    settings.QUIET_APPCONFIG_FILE = str(tmp_path / "flags.json")
    (tmp_path / "flags.json").write_text(json.dumps({"other": True, "telemetry-quiet-mode-watch": "info"}))
    settings.LAUNCHDARKLY_PROJECT = "default"
    settings.LAUNCHDARKLY_TOKEN = ""
    flags.set_provider_for_tests(flags.InMemoryProvider({quiet.FLAG: True}))
    yield
    flags.set_provider_for_tests(None)


@pytest.fixture
def ld(settings, tmp_path):
    """The LaunchDarkly stand-in on a free port, with acme's flag served at `warn`."""
    server = standin.serve(0, str(tmp_path / "ld.json"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    settings.LAUNCHDARKLY_URL = f"http://127.0.0.1:{server.server_address[1]}"
    requests.post(f"{settings.LAUNCHDARKLY_URL}/api/v2/flags/default",
                  json={"key": "telemetry-quiet-mode-acme", "variations": LEVELS}, timeout=5)
    yield settings.LAUNCHDARKLY_URL
    server.shutdown()
    server.server_close()


def _ld_value(url, env="production"):
    flag = requests.get(f"{url}/api/v2/flags/default/telemetry-quiet-mode-acme", timeout=5).json()
    return flag["variations"][flag["environments"][env]["fallthrough"]["variation"]]["value"]


def _file(settings) -> dict:
    return json.loads(Path(settings.QUIET_APPCONFIG_FILE).read_text())


def _watch_flag(**kw):
    return QuietFlag.objects.create(service="watch", provider="appconfig", flag_key="telemetry-quiet-mode-watch", **kw)


def _acme_flag():
    return QuietFlag.objects.create(service="acme", provider="launchdarkly", flag_key="telemetry-quiet-mode-acme",
                                    environment="production")


def _assessing(**kw):
    case = make_incident(title="Checkout errors", **kw)
    Case.objects.filter(pk=case.pk).update(stage="assessing", promoted_at=None, assessment_status="assessing")
    case.refresh_from_db()
    return case


def _user(name, tier):
    user = User.objects.create_user(name)
    user.groups.add(Group.objects.get_or_create(name=tier)[0])
    return user


# --- which services ---

def test_a_cases_services_are_its_own_its_policys_and_what_its_evidence_names():
    case = _assessing(service="acme")
    append(case, "evidence_added", "spans", "t1a", {"services": ["payments", 3], "service": "acme"})
    append(case, "note", "n", "t1a", {"service": "search"})
    assert quiet.services_for(case) == {"acme": "case", "payments": "evidence", "search": "evidence"}


# --- lift and restore (AppConfig file, Watch's own flag) ---

def test_a_lift_changes_the_flag_and_the_restore_puts_it_back(settings):
    _watch_flag()
    case = _assessing(service="watch")
    row = quiet.lift(case, "watch", actor="t1a")
    assert (row.state, row.previous_value, row.lifted_value) == ("active", "info", "debug")
    assert _file(settings) == {"other": True, "telemetry-quiet-mode-watch": "debug"}
    assert quiet.lift(case, "watch", actor="t1a") == row  # idempotent
    done = quiet.end(row, actor="t1a", note="done")
    assert done.state == "restored"
    assert _file(settings)["telemetry-quiet-mode-watch"] == "info"
    kinds = list(case.history.values_list("kind", flat=True))
    assert kinds[-2:] == ["telemetry_lifted", "telemetry_restored"]
    assert quiet.end(done, actor="t1a", note="again").state == "restored"  # already ended: a no-op


def test_a_flag_changed_by_hand_is_left_as_it_is(settings):
    _watch_flag()
    row = quiet.lift(_assessing(), "watch", actor="t1a")
    Path(settings.QUIET_APPCONFIG_FILE).write_text(json.dumps({"telemetry-quiet-mode-watch": "warn"}))
    left = quiet.end(row, actor="system:quiet-mode", note="the case closed")
    assert left.state == "left"
    assert "someone changed it" in left.note
    assert _file(settings)["telemetry-quiet-mode-watch"] == "warn"


def test_two_cases_share_a_lift_and_only_the_last_restores(settings):
    _watch_flag()
    first, second = _assessing(), _assessing()
    a = quiet.lift(first, "watch", actor="t1a")
    b = quiet.lift(second, "watch", actor="t1b")
    assert b.previous_value == "info"  # the real quiet value, not the lifted one
    assert quiet.end(a, actor="t1a", note="done").state == "released"
    assert _file(settings)["telemetry-quiet-mode-watch"] == "debug"
    assert quiet.end(b, actor="t1b", note="done").state == "restored"
    assert _file(settings)["telemetry-quiet-mode-watch"] == "info"


def test_a_flag_already_at_the_lifted_value_isnt_written(settings):
    _watch_flag(lifted_value="info")
    row = quiet.lift(_assessing(), "watch", actor="t1a")
    assert row.previous_value == row.lifted_value == "info"


def test_the_cap_limits_how_many_services_are_lifted(settings):
    settings.QUIET_MAX_LIFTS = 1
    _watch_flag()
    QuietFlag.objects.create(service="search", provider="appconfig", flag_key="telemetry-quiet-mode-search")
    case = _assessing()
    quiet.lift(case, "watch", actor="t1a")
    with pytest.raises(quiet.Capped, match="the limit is 1"):
        quiet.lift(case, "search", actor="t1a")


def test_an_unmapped_service_is_refused():
    case = _assessing()
    with pytest.raises(ValueError, match="No quiet-mode flag"):
        quiet.lift(case, "nowhere", actor="t1a")


def test_a_provider_failure_is_recorded_not_raised(settings):
    _watch_flag()
    settings.QUIET_APPCONFIG_FILE = "/nonexistent/flags.json"
    row = quiet.lift(_assessing(), "watch", actor="t1a")
    assert row.state == "failed"
    assert "not found" in row.note
    assert row.case.history.filter(kind="telemetry_lift_failed").exists()


def test_a_failed_restore_stays_active_and_says_so_once(settings):
    _watch_flag()
    row = quiet.lift(_assessing(), "watch", actor="t1a")
    Path(settings.QUIET_APPCONFIG_FILE).write_text("not json")
    for _ in range(2):
        assert quiet.end(row, actor="system:quiet-mode", note="closed").state == "active"
    assert row.case.history.filter(kind="telemetry_restore_failed").count() == 1


# --- a person's decisions ---

def test_decide_lifts_and_restores_and_refuses_what_it_cant():
    _watch_flag()
    case = _assessing()
    assert quiet.decide(case, service="watch", decision="lift", actor="t1a").why == "person"
    assert quiet.decide(case, service="watch", decision="restore", actor="t1a", reason="enough").state == "restored"
    with pytest.raises(ValueError, match="isn't lifted"):
        quiet.decide(case, service="watch", decision="restore", actor="t1a")
    with pytest.raises(ValueError, match="decision is one of"):
        quiet.decide(case, service="watch", decision="maybe", actor="t1a")
    Case.objects.filter(pk=case.pk).update(stage="closed")
    case.refresh_from_db()
    with pytest.raises(ValueError, match="only while the case is open"):
        quiet.decide(case, service="watch", decision="lift", actor="t1a")


# --- the sweep ---

def test_the_sweep_lifts_for_open_cases_and_restores_when_they_close(settings):
    _watch_flag()
    case = _assessing(service="watch")
    _assessing(service="unmapped")
    counts = cadence.tick()
    assert counts["telemetry_lifts"] == 1
    row = case.telemetry_lifts.get()
    assert (row.why, row.lifted_by) == ("case", quiet.ACTOR)
    assert cadence.tick()["telemetry_lifts"] == 0  # once per case and service
    Case.objects.filter(pk=case.pk).update(stage="closed")
    assert cadence.tick()["telemetry_restores"] == 1
    row.refresh_from_db()
    assert row.state == "restored"
    assert "the case is closed" in row.note


def test_the_sweep_restores_at_the_time_limit_and_doesnt_lift_again(settings):
    _watch_flag()
    case = _assessing(service="watch")
    cadence.tick()
    TelemetryLift.objects.update(hard_limit_at=timezone.now() - timedelta(seconds=1))
    counts = cadence.tick()
    assert (counts["telemetry_restores"], counts["telemetry_lifts"]) == (1, 0)
    assert "time limit" in case.telemetry_lifts.get().note


def test_the_sweep_counts_a_capped_lift(settings):
    settings.QUIET_MAX_LIFTS = 0
    _watch_flag()
    _assessing(service="watch")
    assert cadence.tick()["telemetry_capped"] == 1


def test_with_the_flag_off_nothing_is_lifted_but_lifts_still_end(settings):
    _watch_flag()
    case = _assessing(service="watch")
    row = quiet.lift(case, "watch", actor="t1a")
    flags.set_provider_for_tests(flags.InMemoryProvider({}))
    Case.objects.filter(pk=case.pk).update(stage="closed")
    _assessing(service="watch")
    counts = cadence.tick()
    assert (counts["telemetry_lifts"], counts["telemetry_restores"]) == (0, 1)
    row.refresh_from_db()
    assert row.state == "restored"


def test_with_nothing_mapped_the_sweep_does_nothing():
    _assessing(service="watch")
    assert cadence.tick()["telemetry_lifts"] == 0


# --- LaunchDarkly, through the stand-in ---

def test_launchdarkly_lift_and_restore(ld):
    _acme_flag()
    case = _assessing(service="acme")
    row = quiet.lift(case, "acme", actor="t1a")
    assert (row.state, row.previous_value) == ("active", "warn")
    assert _ld_value(ld) == "debug"
    assert _ld_value(ld, "test") == "warn"  # one environment only
    assert quiet.end(row, actor="t1a", note="done").state == "restored"
    assert _ld_value(ld) == "warn"


@pytest.mark.parametrize("change, message", [
    ({"environment": "nowhere"}, "no environment nowhere"),
    ({"environment": ""}, "No LaunchDarkly environment"),
    ({"lifted_value": "trace"}, "no variation 'trace'"),
    ({"flag_key": "telemetry-quiet-mode-missing"}, "answered 404"),
])
def test_launchdarkly_refusals_are_recorded(ld, change, message):
    flag = _acme_flag()
    QuietFlag.objects.filter(pk=flag.pk).update(**change)
    row = quiet.lift(_assessing(), "acme", actor="t1a")
    assert row.state == "failed"
    assert message in row.note


def test_launchdarkly_off_or_rollout_is_refused(ld):
    flag = _acme_flag()
    url = f"{ld}/api/v2/flags/default/telemetry-quiet-mode-acme"
    semantic = {"Content-Type": quiet_providers.LaunchDarkly.SEMANTIC}
    requests.patch(url, data=json.dumps({"environmentKey": "production", "instructions": [{"kind": "turnFlagOff"}]}),
                   headers=semantic, timeout=5)
    provider = quiet_providers.LaunchDarkly()
    assert provider.get(flag) == "warn"  # the off variation
    with pytest.raises(quiet_providers.ProviderError, match="is off"):
        provider.set(flag, "debug", "r")


def test_launchdarkly_unconfigured_or_unreachable(settings):
    flag = _acme_flag()
    settings.LAUNCHDARKLY_PROJECT = ""
    provider = quiet_providers.LaunchDarkly()
    with pytest.raises(quiet_providers.ProviderError, match="isn't configured"):
        provider.get(flag)
    settings.LAUNCHDARKLY_PROJECT = "default"
    settings.LAUNCHDARKLY_URL = "http://127.0.0.1:1"
    with pytest.raises(quiet_providers.ProviderError, match="unreachable"):
        provider.get(flag)


def test_launchdarkly_sends_the_token(settings):
    flag = _acme_flag()
    settings.LAUNCHDARKLY_TOKEN = "api-test"
    seen = {}

    class Reply:
        status_code = 200

        @staticmethod
        def json():
            return {"variations": [{"_id": "a", "value": "warn"}],
                    "environments": {"production": {"on": True, "fallthrough": {}}}}

    class Session:
        @staticmethod
        def request(method, url, **kwargs):
            seen.update(kwargs["headers"])
            return Reply()

    provider = quiet_providers.LaunchDarkly(Session())
    with pytest.raises(quiet_providers.ProviderError, match="rollout"):
        provider.get(flag)
    assert seen["Authorization"] == "api-test"


# --- AppConfig in AWS ---

def _aws(settings):
    settings.QUIET_APPCONFIG_APPLICATION_ID = "app"
    settings.QUIET_APPCONFIG_ENVIRONMENT_ID = "env"
    settings.QUIET_APPCONFIG_PROFILE_ID = "prof"
    import boto3
    client = boto3.client("appconfig", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    return client, Stubber(client)


def test_appconfig_aws_reads_and_deploys_a_new_version(settings):
    client, stub = _aws(settings)
    ids = {"ApplicationId": "app", "ConfigurationProfileId": "prof"}
    doc = json.dumps({"telemetry-quiet-mode-watch": "info"}).encode()
    for _ in range(2):
        stub.add_response("list_hosted_configuration_versions",
                          {"Items": [{"VersionNumber": 7}]}, {**ids, "MaxResults": 1})
        stub.add_response("get_hosted_configuration_version",
                          {"Content": io.BytesIO(doc), "VersionNumber": 7}, {**ids, "VersionNumber": 7})
    stub.add_response("create_hosted_configuration_version", {"VersionNumber": 8},
                      {**ids, "Content": json.dumps({"telemetry-quiet-mode-watch": "debug"}).encode(),
                       "ContentType": "application/json", "Description": "lift", "LatestVersionNumber": 7})
    stub.add_response("start_deployment", {"DeploymentNumber": 1},
                      {"ApplicationId": "app", "EnvironmentId": "env", "ConfigurationProfileId": "prof",
                       "DeploymentStrategyId": "AppConfig.AllAtOnce", "ConfigurationVersion": "8", "Description": "lift"})
    flag = _watch_flag()
    provider = quiet_providers.AppConfigAws(client)
    with stub:
        assert provider.get(flag) == "info"
        provider.set(flag, "debug", "lift")
    stub.assert_no_pending_responses()


def test_appconfig_aws_with_no_versions_and_failures(settings):
    client, stub = _aws(settings)
    flag = _watch_flag()
    provider = quiet_providers.AppConfigAws(client)
    stub.add_response("list_hosted_configuration_versions", {"Items": []})
    stub.add_client_error("list_hosted_configuration_versions", "ResourceNotFoundException")
    stub.add_response("list_hosted_configuration_versions", {"Items": []})
    stub.add_client_error("create_hosted_configuration_version", "ConflictException")
    with stub:
        assert provider.get(flag) == ""
        with pytest.raises(quiet_providers.ProviderError, match="read failed"):
            provider.get(flag)
        with pytest.raises(quiet_providers.ProviderError, match="write failed"):
            provider.set(flag, "debug", "lift")
    settings.QUIET_APPCONFIG_PROFILE_ID = ""
    with pytest.raises(quiet_providers.ProviderError, match="isn't configured"):
        provider.get(flag)


def test_the_provider_follows_the_flag_and_the_mode(settings):
    assert isinstance(quiet_providers.for_flag(QuietFlag(provider="launchdarkly")), quiet_providers.LaunchDarkly)
    assert isinstance(quiet_providers.for_flag(QuietFlag(provider="appconfig")), quiet_providers.AppConfigFile)
    settings.QUIET_APPCONFIG_MODE = "aws"
    provider = quiet_providers.for_flag(QuietFlag(provider="appconfig"))
    assert isinstance(provider, quiet_providers.AppConfigAws)
    assert provider.client() is provider.client()


def test_a_broken_flags_file_is_a_provider_error(settings):
    Path(settings.QUIET_APPCONFIG_FILE).write_text("{")
    provider, flag = quiet_providers.AppConfigFile(), QuietFlag(flag_key="x")
    with pytest.raises(quiet_providers.ProviderError, match="valid JSON"):
        provider.get(flag)


# --- the surfaces ---

def test_lifts_on_the_api_mcp_case_page_and_detail(settings):
    _watch_flag()
    t1 = _user("t1", "T1")
    case = _assessing(service="watch")
    api = APIClient()
    api.force_authenticate(t1)
    reply = api.post(f"/api/cases/{case.number}/actions/telemetry/", {"service": "watch", "decision": "lift"},
                     format="json")
    assert reply.status_code == 200, reply.content
    detail = api.get(f"/api/cases/{case.number}/").json()
    assert [(row["service"], row["state"]) for row in detail["telemetry_lifts"]] == [("watch", "active")]
    assert api.get("/api/cases/").json()[0]["telemetry_lifts"] is None  # detail only
    page = Client()
    page.force_login(t1)
    html = page.get(f"/ui/assessments/{case.pk}/").content.decode()
    assert "Telemetry quiet mode" in html
    assert "Restore quiet mode" in html
    token = mcp_server._principal.set(t1.pk)
    try:
        done = mcp_server.lift_telemetry(case.number, "watch", "restore", reason="enough")
        refused = mcp_server.lift_telemetry(case.number, "watch", "restore")
    finally:
        mcp_server._principal.reset(token)
    assert "error" not in done, done
    assert "isn't lifted" in refused["error"]
    assert page.post(f"/ui/assessments/{case.pk}/", {"action": "telemetry", "telemetry-service": "watch",
                                                      "telemetry-decision": "lift"}).status_code == 302
    assert case.telemetry_lifts.filter(state="active").count() == 1


# --- Watch follows its own flag ---

def test_the_logging_filter_follows_the_flag():
    flags.set_provider_for_tests(flags.InMemoryProvider({"telemetry-quiet-mode-watch": "warn"}))
    gate = quiet_logging.QuietModeFilter()
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "m", None, None)
    assert gate.filter(record) is False
    flags.set_provider_for_tests(flags.InMemoryProvider({"telemetry-quiet-mode-watch": "debug"}))
    assert gate.floor() == logging.WARNING  # cached for TTL seconds
    assert gate.floor(now=10**9) == logging.DEBUG
    assert gate.filter(record) is True


def test_the_logging_filter_falls_back_and_doesnt_recurse(monkeypatch):
    gate = quiet_logging.QuietModeFilter()

    def broken(name, default=None):
        raise RuntimeError("no agent")

    monkeypatch.setattr(flags, "value", broken)
    assert gate.floor(now=10**9) == gate._default
    gate._busy.on = True
    assert gate.floor(now=10**10) == gate._default
    assert quiet_logging.level_of("nonsense", logging.ERROR) == logging.ERROR
