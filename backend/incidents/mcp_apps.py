"""MCP Apps (ADR-084, F-087): cards drawn in the chat harness.

MCP Apps (SEP-1865, `io.modelcontextprotocol/ui`, spec 2026-01-26, Stable) lets a tool name a `ui://`
HTML resource that the host draws in a sandboxed iframe and hands the tool's result to. The Python SDK
ships it (`mcp.server.apps`), so nothing here speaks the wire format by hand: we register the card
resources on an `Apps` extension and stamp `_meta.ui.resourceUri` on the existing tools.

A card is presentation only. The tool's result is unchanged, so a host without Apps (Claude Code's
terminal, or a harness like Mobot until it renders them) gets the same text and structured data, and
the model always sees the data, never only a picture. Cards hold no data of their own: the HTML is
static, served to anyone who can list resources, and draws only what the host passes in.

Rules the card keeps (tested in test_mcp_apps.py):
- **Taps only look.** A card may call only READ_ONLY tools itself. Anything that changes a case goes
  into the chat as the person's message (`ui/message`), so the assistant still confirms, and the
  action still carries the tier the person saw (`expected_tier`, ADR-077).
- **Nothing leaves the sandbox.** No external scripts, styles, fonts or connections: the default
  MCP Apps CSP (no `csp` metadata) is what we want.
"""
from pathlib import Path

from mcp.server.apps import Apps
from mcp.server.extension import Extension

from . import flags

FLAG = "mcp_apps"

CARD = "ui://watch/card.html"

# One card draws every tool below, recognising the result's shape (a case, a list of cases, the review
# queue, a draft, a customer's status feed), and taps between them (a list row opens its case, Back, Refresh).
CARD_FOR = dict.fromkeys((
    "get_case",             # case.detail: stage, tier, SLA clock, escalation ladder, drafts, verification, history
    "list_cases",           # case.list: rows that open the case
    "list_pending_reviews",  # communication.pending: the review queue with live countdowns
    "get_communication",    # communication.detail: a draft in full, with send / edit / don't send as asks
    "list_status_updates",  # feed.read: what a customer's assistant sees, verification requests first
    "get_escalation_record",  # case.escalation_record: each tier exit against its limit, grading as asks
    "get_report",           # reports: headline numbers, incidents per day, where they came from
), CARD)

# Tools the card may call itself (via the host's tools/call). Reads only: every tool here serves only read
# capabilities in the surface registry, and a test holds the card's source to this set.
READ_ONLY = frozenset(CARD_FOR)

_CARDS = Path(__file__).with_name("mcp_cards")


def enabled() -> bool:
    """Read when the MCP process starts, like `mcp_events` (ADR-078 §6). Default on: the extension is
    Stable and purely additive (a host that doesn't negotiate it ignores the metadata)."""
    return flags.is_enabled(FLAG, default=True)


def card_html(name: str) -> str:
    return (_CARDS / name).read_text(encoding="utf-8")


def build() -> Apps:
    apps = Apps()
    apps.add_html_resource(CARD, card_html("card.html"), name="watch-card", title="Watch",
                           description="Watch's card: a case (stage, tier, SLA clock, escalation, drafts, "
                                       "customer verification, history), a list of cases, the review queue, "
                                       "a draft, or a customer's status feed.",
                           prefers_border=True)
    return apps


def extensions() -> list[Extension]:
    return [build()] if enabled() else []


def tool_meta(name: str) -> dict | None:
    """The `_meta` for a tool that has a card, or None. Tools stay registered through mcp_server's own
    wrapper (auth, error mapping); only the metadata comes from here."""
    uri = CARD_FOR.get(name)
    return {"ui": {"resourceUri": uri}} if uri and enabled() else None
