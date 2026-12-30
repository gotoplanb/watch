"""Where telemetry quiet-mode flags live (ADR-088): AWS AppConfig and LaunchDarkly.

Each provider reads and writes one flag's value. Watch's own flags are in AppConfig (ADR-003); the
services Watch watches are likely to keep theirs in LaunchDarkly. Credentials come from settings, which
the adopter fills in; nothing here creates or stores them.

- AppConfig, `file` mode (local dev): the AppConfig Agent serves `local/flags/...` as is, so a write is
  an edit of that JSON file, picked up on the agent's next poll.
- AppConfig, `aws` mode: a write is a new hosted configuration version (guarded by the latest version
  number, so a concurrent edit fails rather than being overwritten) and a deployment with the configured
  strategy (fast by default). The profile is freeform JSON, a map of flag name to value.
- LaunchDarkly: the value served when targeting is on is the fallthrough variation in one environment; a
  write is a semantic patch that changes it. The token should carry a custom role that can only update
  `telemetry-quiet-mode-*` flags.
"""
import json
import logging
from pathlib import Path

import requests
from django.conf import settings


logger = logging.getLogger(__name__)


class ProviderError(Exception):
    pass


class AppConfigFile:
    def __init__(self, path=None):
        self.path = Path(path or settings.QUIET_APPCONFIG_FILE)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            raise ProviderError(f"AppConfig flags file not found: {self.path}") from None
        except ValueError as exc:
            raise ProviderError(f"AppConfig flags file isn't valid JSON: {exc}") from None

    def get(self, flag) -> str:
        return str(self._load().get(flag.flag_key, ""))

    def set(self, flag, value: str, reason: str) -> None:
        doc = self._load()
        doc[flag.flag_key] = value
        self.path.write_text(json.dumps(doc, indent=2) + "\n")
        logger.info("Set %s to %s in %s: %s", flag.flag_key, value, self.path.name, reason)


class AppConfigAws:
    def __init__(self, client=None):
        self._client = client

    def client(self):
        if self._client is None:
            import boto3
            self._client = boto3.client("appconfig", region_name=settings.AWS_REGION)
        return self._client

    def _ids(self) -> dict:
        ids = {"ApplicationId": settings.QUIET_APPCONFIG_APPLICATION_ID,
               "ConfigurationProfileId": settings.QUIET_APPCONFIG_PROFILE_ID}
        if not all(ids.values()) or not settings.QUIET_APPCONFIG_ENVIRONMENT_ID:
            raise ProviderError("AppConfig isn't configured: set QUIET_APPCONFIG_APPLICATION_ID, "
                                "QUIET_APPCONFIG_ENVIRONMENT_ID and QUIET_APPCONFIG_PROFILE_ID")
        return ids

    def _latest(self) -> tuple[int, dict]:
        ids = self._ids()
        try:
            items = self.client().list_hosted_configuration_versions(**ids, MaxResults=1).get("Items", [])
            if not items:
                return 0, {}
            version = items[0]["VersionNumber"]
            body = self.client().get_hosted_configuration_version(**ids, VersionNumber=version)["Content"].read()
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"AppConfig read failed: {exc}") from None
        return version, json.loads(body or b"{}")

    def get(self, flag) -> str:
        return str(self._latest()[1].get(flag.flag_key, ""))

    def set(self, flag, value: str, reason: str) -> None:
        version, doc = self._latest()
        doc[flag.flag_key] = value
        ids = self._ids()
        try:
            made = self.client().create_hosted_configuration_version(
                **ids, Content=json.dumps(doc).encode(), ContentType="application/json",
                Description=reason[:1024], **({"LatestVersionNumber": version} if version else {}))
            self.client().start_deployment(
                ApplicationId=ids["ApplicationId"], EnvironmentId=settings.QUIET_APPCONFIG_ENVIRONMENT_ID,
                ConfigurationProfileId=ids["ConfigurationProfileId"],
                DeploymentStrategyId=settings.QUIET_APPCONFIG_STRATEGY_ID,
                ConfigurationVersion=str(made["VersionNumber"]), Description=reason[:1024])
        except Exception as exc:
            raise ProviderError(f"AppConfig write failed: {exc}") from None


class LaunchDarkly:
    SEMANTIC = "application/json; domain-model=launchdarkly.semanticpatch"

    def __init__(self, session=None):
        self.http = session or requests

    def _url(self, flag) -> str:
        if not settings.LAUNCHDARKLY_PROJECT:
            raise ProviderError("LaunchDarkly isn't configured: set LAUNCHDARKLY_PROJECT (and LAUNCHDARKLY_TOKEN)")
        if not flag.environment:
            raise ProviderError(f"No LaunchDarkly environment set for {flag.service}'s quiet flag")
        return f"{settings.LAUNCHDARKLY_URL.rstrip('/')}/api/v2/flags/{settings.LAUNCHDARKLY_PROJECT}/{flag.flag_key}"

    def _headers(self, content_type="application/json") -> dict:
        headers = {"Content-Type": content_type}
        if settings.LAUNCHDARKLY_TOKEN:
            headers["Authorization"] = settings.LAUNCHDARKLY_TOKEN
        return headers

    def _call(self, method, url, **kwargs) -> dict:
        try:
            resp = self.http.request(method, url, timeout=10, **kwargs)
        except requests.RequestException as exc:
            raise ProviderError(f"LaunchDarkly unreachable: {exc}") from None
        if resp.status_code >= 400:
            raise ProviderError(f"LaunchDarkly answered {resp.status_code}: {resp.text[:200]}")
        return resp.json()

    def _flag(self, flag) -> tuple[dict, dict]:
        body = self._call("GET", self._url(flag), params={"env": flag.environment}, headers=self._headers())
        env = body.get("environments", {}).get(flag.environment)
        if env is None:
            raise ProviderError(f"LaunchDarkly flag {flag.flag_key} has no environment {flag.environment}")
        return body, env

    def get(self, flag) -> str:
        body, env = self._flag(flag)
        index = env.get("fallthrough", {}).get("variation") if env.get("on") else env.get("offVariation")
        variations = body.get("variations", [])
        if index is None or index >= len(variations):
            raise ProviderError(f"LaunchDarkly flag {flag.flag_key} serves a rollout, not one value")
        return str(variations[index]["value"])

    def set(self, flag, value: str, reason: str) -> None:
        body, env = self._flag(flag)
        if not env.get("on"):
            raise ProviderError(f"LaunchDarkly flag {flag.flag_key} is off in {flag.environment}; turn targeting on")
        match = [v for v in body.get("variations", []) if str(v["value"]) == value]
        if not match:
            raise ProviderError(f"LaunchDarkly flag {flag.flag_key} has no variation {value!r}")
        patch = {"environmentKey": flag.environment, "comment": reason[:512],
                 "instructions": [{"kind": "updateFallthroughVariationOrRollout", "variationId": match[0]["_id"]}]}
        self._call("PATCH", self._url(flag), data=json.dumps(patch), headers=self._headers(self.SEMANTIC))


def for_flag(flag):
    if flag.provider == "launchdarkly":
        return LaunchDarkly()
    return AppConfigAws() if settings.QUIET_APPCONFIG_MODE == "aws" else AppConfigFile()
