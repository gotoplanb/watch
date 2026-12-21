"""Drive one case through Watch's three interfaces, as real clients do (ADR-080): the REST API (HTTP views
with a `wm_` bearer key), MCP (the tool functions, under the caller's principal) and the `wt` CLI (its
real `main()`, with its HTTP layer routed to Django's test client instead of a socket).

In real use all three act on the same cases at once, from different clients, so the property tests and
the TLA+ conformance checks go through here: an invariant only holds if it holds whichever interface
each step came through.
"""
import contextlib
import io
import json
import sys
from pathlib import Path
from unittest import mock

from django.test import Client

from incidents import apikeys, mcp_server

SURFACES = ("api", "mcp", "cli")
_CLI_SRC = Path(__file__).resolve().parents[3] / "cli" / "src"


def _wt():
    if str(_CLI_SRC) not in sys.path:
        sys.path.insert(0, str(_CLI_SRC))
    import wt.cli
    import wt.http
    return wt.cli, wt.http


class Surfaces:
    """`look(surface, user, number)` → {"tier", "stage"}; `act(surface, user, number, action,
    expected_tier)` → True if the server accepted it. Call `close()` when done."""

    def __init__(self):
        self.client = Client()
        self._wt_cli, self._wt_http = _wt()
        self._users = {}
        self._patches = [
            mock.patch.object(self._wt_cli.config, "server_url", return_value="http://testserver"),
            mock.patch.object(self._wt_cli.config, "key_for", lambda server, username: self._users[username]),
            mock.patch.object(self._wt_cli, "request", self._wt_request),
        ]
        for patch in self._patches:
            patch.start()

    def close(self):
        for patch in reversed(self._patches):
            patch.stop()

    def _key(self, user) -> str:
        key = apikeys.mcp_key_for(user)
        self._users[user.username] = key
        return key

    # --- API ---

    def _api(self, method, path, user, body=None):
        response = self.client.generic(method, path, json.dumps(body) if body is not None else "",
                                       content_type="application/json",
                                       HTTP_AUTHORIZATION=f"Bearer {self._key(user)}")
        return response.status_code, (response.json() if response.content else None)

    # --- the CLI's transport: wt.http.request, answered by the test client ---

    def _wt_request(self, method, url, *, body=None, files=None, raw=None, headers=None, timeout=30,
                    raw_response=False):
        path = url.removeprefix("http://testserver")
        response = self.client.generic(method, path, json.dumps(body) if body is not None else "",
                                       content_type="application/json",
                                       HTTP_AUTHORIZATION=(headers or {}).get("Authorization", ""))
        data = response.json() if response.content else None
        if response.status_code >= 400:
            raise self._wt_http.ApiError(response.status_code, data)
        return data

    def _cli(self, user, *argv) -> tuple[int, str]:
        self._key(user)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = self._wt_cli.main(["--as", user.username, *argv])
        return code, out.getvalue()

    # --- MCP ---

    def _mcp(self, user, tool, **kwargs):
        token = mcp_server._principal.set(user.pk)
        try:
            return getattr(mcp_server, tool)(**kwargs)
        finally:
            mcp_server._principal.reset(token)

    # --- what a client does ---

    def look(self, surface, user, number) -> dict:
        if surface == "api":
            _, case = self._api("GET", f"/api/cases/{number}/", user)
        elif surface == "mcp":
            detail = self._mcp(user, "get_case", number=number)
            case = {"current_tier": detail["current_tier"], "stage": detail["stage"]}
        else:
            code, out = self._cli(user, "--json", "show", number)
            assert code == 0, out
            case = json.loads(out)
        return {"tier": case["current_tier"], "stage": case["stage"]}

    def act(self, surface, user, number, action, expected_tier=None) -> bool:
        if surface == "api":
            body = {"reason": "property test", **({"expected_tier": expected_tier} if expected_tier else {})}
            status, _ = self._api("POST", f"/api/cases/{number}/{action}/", user, body)
            return status == 200
        if surface == "mcp":
            tool = {"ack": "acknowledge", "escalate": "escalate", "resolve": "resolve"}[action]
            result = self._mcp(user, tool, number=number, reason="property test", expected_tier=expected_tier or "")
            return "error" not in result
        code, _ = self._cli(user, action, number, "--reason", "property test",
                            *(["--expect", expected_tier] if expected_tier else []))
        return code == 0
