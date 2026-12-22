"""MCP Apps cards (ADR-084, F-087): get_case names a `ui://` card the host draws; the tool's result is
unchanged, so hosts without Apps get the same data. The card is static HTML that keeps two rules: taps
only look, and nothing leaves the sandbox."""
import re

import pytest
from asgiref.sync import async_to_sync
from mcp import Client
from mcp.client.extension import ClientExtension
from mcp.server.apps import APP_MIME_TYPE, EXTENSION_ID
from mcp.server.mcpserver import MCPServer

from incidents import flags, mcp_apps, mcp_server, surfaces


class AppsHost(ClientExtension):
    """A client that says it can draw MCP Apps, as Claude does."""
    identifier = EXTENSION_ID

    def settings(self):
        return {"mimeTypes": [APP_MIME_TYPE]}


def _with(server, go, host=True):
    async def run():
        async with Client(server, extensions=[AppsHost()] if host else []) as client:
            return await go(client)
    return async_to_sync(run)()


@pytest.fixture
def flag():
    def set_flag(value):
        flags.set_provider_for_tests(flags.InMemoryProvider({} if value is None else {mcp_apps.FLAG: value}))
    yield set_flag
    flags.set_provider_for_tests(None)


def test_on_by_default_and_off_with_the_flag(flag):
    flag(None)
    [apps] = mcp_apps.extensions()
    assert apps.identifier == EXTENSION_ID
    assert mcp_apps.tool_meta("get_case") == {"ui": {"resourceUri": mcp_apps.CASE_CARD}}
    flag(False)
    assert mcp_apps.extensions() == []
    assert mcp_apps.tool_meta("get_case") is None


def test_only_tools_with_a_card_get_metadata():
    assert mcp_apps.tool_meta("acknowledge") is None
    assert mcp_apps.tool_meta("list_status_updates") is None


def test_the_server_offers_apps_and_get_case_names_its_card():
    assert EXTENSION_ID in mcp_server.mcp.extensions
    tools = {t.name: t for t in _with(mcp_server.mcp, lambda c: c.list_tools()).tools}
    assert tools["get_case"].meta["ui"]["resourceUri"] == mcp_apps.CASE_CARD
    assert tools["get_case"].output_schema is not None  # the data travels as structuredContent beside the card
    assert [n for n, t in tools.items() if (t.meta or {}).get("ui")] == ["get_case"]


def test_the_card_is_served_as_an_mcp_app():
    server = MCPServer("watch-test", extensions=[mcp_apps.build()])

    async def go(client):
        listed = await client.list_resources()
        read = await client.read_resource(mcp_apps.CASE_CARD)
        return client.server_capabilities, listed, read

    capabilities, listed, read = _with(server, go)
    assert EXTENSION_ID in capabilities.extensions
    [resource] = [r for r in listed.resources if str(r.uri) == mcp_apps.CASE_CARD]
    assert resource.mime_type == APP_MIME_TYPE
    [content] = read.contents
    assert content.mime_type == APP_MIME_TYPE
    assert content.meta["ui"] == {"prefersBorder": True}  # no csp: the spec's default (nothing external) applies
    assert content.text == mcp_apps.card_html("case.html")


def test_hosts_without_apps_still_get_every_tool():
    tools = _with(mcp_server.mcp, lambda c: c.list_tools(), host=False).tools
    assert "get_case" in {t.name for t in tools}


# --- the card's own rules, read from its source ---

HTML = mcp_apps.card_html("case.html")
SCRIPT = HTML.split("<script>", 1)[1]


def test_taps_only_look():
    called = set(re.findall(r'"tools/call",\s*\{\s*name:\s*"([a-z_]+)"', SCRIPT))
    assert called == {"get_case"}
    assert called <= mcp_apps.READ_ONLY
    # get_case serves only reads in the surface registry; widening READ_ONLY needs the same check
    assert mcp_apps.READ_ONLY == {"get_case"}
    assert {c.name for c in surfaces.CAPABILITIES if c.mcp == "get_case"} == {
        "case.detail", "case.history", "case.engagements"}


def test_actions_go_to_the_chat_with_the_tier_seen():
    assert '"ui/message"' in SCRIPT
    for word in ("Acknowledge", "Escalate", "Resolve"):
        assert f'"{word}"' in SCRIPT
    assert "expected tier" in SCRIPT


def test_nothing_leaves_the_sandbox():
    assert not re.search(r"https?://", HTML)
    assert not re.search(r"\b(src|href)\s*=", HTML)
    assert "@import" not in HTML
    assert "url(" not in HTML


def test_case_text_is_never_parsed_as_html():
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert sink not in SCRIPT


@pytest.mark.django_db
def test_get_case_sends_its_data_as_structured_content():
    """The card draws structuredContent; Claude Code hands the model structuredContent instead of the text,
    so the data must be there in full, not only a picture of it."""
    from django.contrib.auth.models import User

    from incidents.tests.factories import make_incident
    user = User.objects.create(username="carder")
    case = make_incident(title="checkout errors")
    token = mcp_server._principal.set(user.pk)
    try:
        result = _with(mcp_server.mcp, lambda c: c.call_tool("get_case", {"number": case.number}))
    finally:
        mcp_server._principal.reset(token)
    assert not result.is_error
    assert result.structured_content["number"] == case.number
    assert result.structured_content["title"] == "checkout errors"
    assert "transitions" in result.structured_content
    assert "history" in result.structured_content
