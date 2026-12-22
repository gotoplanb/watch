"""MCP Apps cards (ADR-084, F-087): five read tools name one `ui://` card the host draws; their results are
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
    assert mcp_apps.tool_meta("get_case") == {"ui": {"resourceUri": mcp_apps.CARD}}
    flag(False)
    assert mcp_apps.extensions() == []
    assert mcp_apps.tool_meta("get_case") is None


def test_only_tools_with_a_card_get_metadata():
    assert mcp_apps.tool_meta("acknowledge") is None
    assert mcp_apps.tool_meta("answer_request") is None


def test_the_server_offers_apps_and_the_read_tools_name_the_card():
    assert EXTENSION_ID in mcp_server.mcp.extensions
    tools = {t.name: t for t in _with(mcp_server.mcp, lambda c: c.list_tools()).tools}
    with_card = {n for n, t in tools.items() if (t.meta or {}).get("ui")}
    assert with_card == set(mcp_apps.CARD_FOR) - {"list_status_updates"}  # a user doesn't list the feed's tool
    for name in with_card:
        assert tools[name].meta["ui"]["resourceUri"] == mcp_apps.CARD
        assert tools[name].output_schema is not None  # the data travels as structuredContent beside the card


def test_every_tool_with_a_card_exists():
    registered = {t.name for t in mcp_server.mcp._tool_manager.list_tools()}
    assert set(mcp_apps.CARD_FOR) <= registered


def test_the_card_is_served_as_an_mcp_app():
    server = MCPServer("watch-test", extensions=[mcp_apps.build()])

    async def go(client):
        listed = await client.list_resources()
        read = await client.read_resource(mcp_apps.CARD)
        return client.server_capabilities, listed, read

    capabilities, listed, read = _with(server, go)
    assert EXTENSION_ID in capabilities.extensions
    [resource] = [r for r in listed.resources if str(r.uri) == mcp_apps.CARD]
    assert resource.mime_type == APP_MIME_TYPE
    [content] = read.contents
    assert content.mime_type == APP_MIME_TYPE
    assert content.meta["ui"] == {"prefersBorder": True}  # no csp: the spec's default (nothing external) applies
    assert content.text == mcp_apps.card_html("card.html")


def test_hosts_without_apps_still_get_every_tool():
    tools = _with(mcp_server.mcp, lambda c: c.list_tools(), host=False).tools
    assert "get_case" in {t.name for t in tools}


# --- the card's own rules, read from its source ---

HTML = mcp_apps.card_html("card.html")
SCRIPT = HTML.split("<script>", 1)[1]


READS = {"case.detail", "case.history", "case.engagements", "case.list", "communication.detail",
         "communication.pending", "feed.read", "case.escalation_record", "reports"}


def test_taps_only_look():
    # Every Watch tool the card's code names is a read tool, and there is one tools/call, inside look().
    tools = {t.name for t in mcp_server.mcp._tool_manager.list_tools()}
    named = set(re.findall(r'"([a-z_]+)"', SCRIPT)) & tools
    assert named == set(mcp_apps.READ_ONLY)
    assert SCRIPT.count('"tools/call"') == 1
    # and each read tool serves only reads in the surface registry; widening READ_ONLY needs the same check
    for tool in mcp_apps.READ_ONLY:
        assert {c.name for c in surfaces.CAPABILITIES if c.mcp == tool} <= READS, tool


def test_actions_go_to_the_chat_with_the_tier_seen():
    assert '"ui/message"' in SCRIPT
    for word in ("Acknowledge", "Escalate", "Resolve", "Send it now", "Edit it", "Don't send", "Check and answer"):
        assert f'"{word}"' in SCRIPT
    assert "expected tier" in SCRIPT


def test_nothing_leaves_the_sandbox():
    # the SVG namespace is a name, never fetched; nothing else may look like a URL
    assert not re.search(r"https?://", HTML.replace('"http://www.w3.org/2000/svg"', ""))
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


@pytest.mark.django_db
def test_lists_keep_their_text_and_add_structured_content():
    """A list tool's text is one block per row, as it always was; structuredContent wraps the list as
    {result: [...]}, which the card unwraps."""
    import json

    from django.contrib.auth.models import User

    from incidents.tests.factories import make_incident
    user = User.objects.create(username="lister")
    case = make_incident(title="search slow")
    token = mcp_server._principal.set(user.pk)
    try:
        result = _with(mcp_server.mcp, lambda c: c.call_tool("list_cases", {"stage": "incident"}))
    finally:
        mcp_server._principal.reset(token)
    assert [json.loads(block.text)["number"] for block in result.content] == [case.number]
    assert [row["number"] for row in result.structured_content["result"]] == [case.number]
    assert "data.result" in SCRIPT  # the card's unwrapping


@pytest.mark.django_db
def test_a_customer_feed_comes_back_structured_for_the_card():
    from incidents import communications
    from incidents.models import FeedSubscriber
    from incidents.tests.factories import make_incident
    sub = FeedSubscriber.objects.create(name="Acme", slug="acme", customers=["acme-co"])
    case = make_incident(title="checkout errors", customer="acme-co", service="checkout")
    row = communications.draft(case.pk, actor="t1a", subject="Checking", body="Are you affected?",
                               recipients=["feed:acme"], verify="impact")
    communications.send(row.pk, actor="t1a")
    token = mcp_server._feed_subscriber.set(sub.pk)
    try:
        result = _with(mcp_server.mcp, lambda c: c.call_tool("list_status_updates", {}))
    finally:
        mcp_server._feed_subscriber.reset(token)
    [update] = result.structured_content["updates"]
    assert update["request"]["verify"] == "impact"
    assert update["request"]["answered"] is None


@pytest.mark.django_db
def test_a_draft_changed_since_the_person_read_it_is_not_sent():
    """The draft view's "Send it now" names the version on screen; MCP's send refuses a stale one, as the
    API and `wt` do (ADR-077's rule for tiers, applied to drafts)."""
    from django.contrib.auth.models import Group, User

    from incidents import communications
    from incidents.models import Communication
    from incidents.tests.factories import make_incident
    user = User.objects.create(username="sender")
    user.groups.add(Group.objects.get_or_create(name="T1")[0])
    case = make_incident(title="checkout errors")
    row = communications.draft(case.pk, actor="t1a", subject="v1", body="first", recipients=["ops@acme.example"])
    seen = Communication.objects.get(pk=row.pk).revision
    token = mcp_server._principal.set(user.pk)
    try:
        assert "error" not in mcp_server.edit_communication(str(row.pk), "v2", "second", "ops@acme.example")
        stale = mcp_server.send_communication(str(row.pk), expected_version=seen)
        assert stale == {"error": "This draft changed. Refresh before acting on it."}
        assert Communication.objects.get(pk=row.pk).state == "review"
        fresh = mcp_server.send_communication(str(row.pk), expected_version=seen + 1)
        assert "error" not in fresh, fresh
        assert Communication.objects.get(pk=row.pk).state == "sent"
        assert "error" in mcp_server.send_communication("not-a-uuid")
    finally:
        mcp_server._principal.reset(token)
