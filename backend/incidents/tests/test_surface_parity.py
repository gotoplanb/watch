"""API, MCP and wt parity (ADR-080). In real use all three act on the same cases at once from different
clients, so every capability is on all three, or the registry (incidents/surfaces.py) says why not.

Structure: every MCP tool, API route and wt command is in the registry; every row covers its three
surfaces (an entry, an exemption with a reason, or a listed gap); GAPS only shrinks.
Shapes: the same thing read through each interface has the same fields.
"""
import json
from pathlib import Path

import pytest
from django.contrib.auth.models import Group, User
from django.urls import URLPattern, URLResolver, get_resolver

from incidents import communications, feed, mcp_server, surfaces
from incidents.models import FeedSubscriber
from incidents.operations_ui import WORKSPACE_ACTIONS
from incidents.tests.factories import make_incident
from incidents.tests.surfaces_harness import Surfaces

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _wt_importable(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "cli" / "src"))


def _mcp_tools() -> set[str]:
    return {t.name for t in mcp_server.mcp._tool_manager.list_tools()}


def _api_routes() -> set[str]:
    def walk(patterns, prefix=""):
        for p in patterns:
            if isinstance(p, URLResolver):
                yield from walk(p.url_patterns, prefix + str(p.pattern))
            elif isinstance(p, URLPattern) and p.name:
                yield prefix + str(p.pattern), p.name
    return {name for path, name in walk(get_resolver().url_patterns) if path.startswith("api/")}


def _wt_commands() -> dict:
    from wt import parser
    return next(a for a in parser.build()._actions if a.dest == "command").choices


def _registered(surface) -> set[str]:
    values = {c.on(surface) for c in surfaces.CAPABILITIES if c.on(surface)}
    if surface == surfaces.API:
        return {v.split(":")[0] for v in values}
    if surface == surfaces.WT:
        return {v.split()[0] for v in values}
    return values


# --- structure ---

def test_every_mcp_tool_is_registered_and_every_registered_tool_exists():
    assert _mcp_tools() - _registered(surfaces.MCP) == set(), "MCP tools missing from incidents/surfaces.py"
    assert _registered(surfaces.MCP) - _mcp_tools() == set(), "registry names MCP tools that don't exist"


def test_every_api_route_is_registered_and_every_registered_route_exists():
    assert _api_routes() - _registered(surfaces.API) == set(), "API routes missing from incidents/surfaces.py"
    assert _registered(surfaces.API) - _api_routes() == set(), "registry names API routes that don't exist"


def test_every_wt_command_is_registered_and_every_registered_command_exists():
    commands = set(_wt_commands())
    assert commands - _registered(surfaces.WT) == set(), "wt commands missing from incidents/surfaces.py"
    assert _registered(surfaces.WT) - commands == set(), "registry names wt commands that don't exist"


def test_wt_do_names_real_workspace_actions():
    from wt import actions
    for capability in surfaces.CAPABILITIES:
        if capability.wt.startswith("do "):
            assert capability.wt.split()[1] in actions.ACTIONS, capability.name


def test_every_workspace_action_is_on_all_three():
    rows = {c.api.split(":", 1)[1]: c for c in surfaces.CAPABILITIES if c.api.startswith("case-actions:")}
    assert set(rows) == set(WORKSPACE_ACTIONS)
    for action, capability in rows.items():
        assert capability.mcp == mcp_server.LIFECYCLE_TOOLS["workspace"][action], action
        assert capability.wt, action


def test_every_capability_covers_all_three_surfaces():
    missing = set()
    for capability in surfaces.CAPABILITIES:
        for surface in surfaces.SURFACES:
            if capability.on(surface):
                assert surface not in capability.exempt, f"{capability.name} is on {surface} and exempt from it"
                continue
            if surface in capability.exempt:
                assert capability.exempt[surface].strip(), f"{capability.name}: an exemption needs a reason"
                continue
            missing.add((capability.name, surface))
    assert missing - surfaces.gaps() == set(), "new parity gaps: add the surface, or an exemption with a reason"
    assert surfaces.gaps() - missing == set(), "closed gaps still listed in surfaces.GAPS: remove them"


def test_capability_names_are_unique():
    names = [c.name for c in surfaces.CAPABILITIES]
    assert len(names) == len(set(names))


# --- shapes: the same thing, read through each interface ---

@pytest.fixture
def harness():
    h = Surfaces()
    yield h
    h.close()


@pytest.fixture
def t3():
    user = User.objects.create_user("parity-t3")
    user.groups.add(Group.objects.get_or_create(name="T3")[0])
    return user


@pytest.mark.django_db
def test_case_detail_has_the_same_fields_on_api_mcp_and_wt(harness, t3):
    case = make_incident(title="parity", customer="acme-co", service="checkout")
    _, api = harness._api("GET", f"/api/cases/{case.number}/", t3)
    mcp = harness._mcp(t3, "get_case", number=case.number)
    code, out = harness._cli(t3, "--json", "show", case.number)
    assert code == 0
    cli = json.loads(out)
    assert set(api) - set(mcp) == set(), "fields the API's case detail has and MCP's get_case doesn't"
    assert set(api) - set(cli) == set(), "fields the API's case detail has and wt show --json doesn't"
    for field in api:
        if field != "transitions":  # MCP renders transitions with actor names
            assert mcp[field] == api[field], field


@pytest.mark.django_db
def test_a_communication_reads_the_same_on_api_mcp_and_wt(harness, t3):
    case = make_incident(title="parity")
    row = communications.draft(case.pk, actor="t1a", subject="s", body="the body", recipients=["ops@customer.example"])
    _, api = harness._api("GET", f"/api/communications/{row.pk}/", t3)
    mcp = harness._mcp(t3, "get_communication", id=str(row.pk))
    code, out = harness._cli(t3, "--json", "comm", str(row.pk))
    assert code == 0
    assert api == mcp == json.loads(out)
    assert api["body"] == "the body"
    assert harness._mcp(t3, "get_communication", id="nope") == {"error": "no communication 'nope'"}
    _, listed = harness._api("GET", f"/api/cases/{case.number}/communications/", t3)
    assert listed == harness._mcp(t3, "list_communications", number=case.number)


@pytest.mark.django_db
def test_a_feed_reads_and_replies_the_same_on_api_mcp_and_wt(harness, settings):
    from django.test import Client

    from incidents import apikeys
    sub = FeedSubscriber.objects.create(name="Acme", slug="acme", customers=["acme-co"])
    case = make_incident(title="parity", customer="acme-co", service="checkout")
    row = communications.draft(case.pk, actor="t1a", subject="s", body="b", recipients=["feed:acme"], verify="impact")
    communications.send(row.pk, actor="t1a")
    key = apikeys.feed_key_for(sub)
    api = Client().get("/api/feed/", HTTP_AUTHORIZATION=f"Bearer {key}").json()
    tokens = [(mcp_server._feed_subscriber, mcp_server._feed_subscriber.set(sub.pk)),
              (mcp_server._principal, mcp_server._principal.set(None))]
    try:
        mcp = mcp_server.list_status_updates()
        mcp_reply = mcp_server.answer_request(str(row.pk), "affected", "4%")
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
    key_file = Path(settings.BASE_DIR) / ".parity-feed.key"
    key_file.write_text(key)
    try:
        harness._key(User.objects.get_or_create(username="nobody")[0])
        code, out = harness._cli(User.objects.get(username="nobody"), "--json", "feed", "--key-file", str(key_file))
        assert code == 0
        cli = json.loads(out)
        code, out = harness._cli(User.objects.get(username="nobody"), "--json", "feed", "--key-file", str(key_file),
                                 "message", case.number, "hello")
        cli_reply = json.loads(out)
    finally:
        key_file.unlink()
    assert api == mcp == cli
    assert set(mcp_reply) == set(cli_reply) == set(feed.reply_json(sub.replies.first()))
