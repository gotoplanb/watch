"""MCP Apps (ADR-084, F-087): cards drawn in the chat harness.

MCP Apps (SEP-1865, `io.modelcontextprotocol/ui`, spec 2026-01-26, Stable) lets a tool name a `ui://`
HTML resource that the host draws in a sandboxed iframe and hands the tool's result to. The Python SDK
ships it (`mcp.server.apps`), so nothing here speaks the wire format by hand: we register the card
resources on an `Apps` extension and stamp `_meta.ui.resourceUri` on the existing tools.

A card is presentation only. The tool's result is unchanged, so a host without Apps (Claude Code's
terminal, or a harness like Mobot until it renders them) gets the same text and structured data, and
the model always sees the data, never only a picture. Cards hold no data of their own: the HTML is
static, served to anyone who can list resources, and draws only what the host passes in.

Rules the card code keeps (tested in test_mcp_apps.py):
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

CASE_CARD = "ui://watch/case.html"

# Tools a card may call itself (via the host's tools/call). Reads only; a test holds every card to it.
READ_ONLY = frozenset({"get_case"})

_CARDS = Path(__file__).with_name("mcp_cards")

# tool name -> the card that draws its result
CARD_FOR = {"get_case": CASE_CARD}


def enabled() -> bool:
    """Read when the MCP process starts, like `mcp_events` (ADR-078 §6). Default on: the extension is
    Stable and purely additive (a host that doesn't negotiate it ignores the metadata)."""
    return flags.is_enabled(FLAG, default=True)


def card_html(name: str) -> str:
    return (_CARDS / name).read_text(encoding="utf-8")


def build() -> Apps:
    apps = Apps()
    apps.add_html_resource(CASE_CARD, card_html("case.html"), name="case-card", title="Watch case",
                           description="A Watch case: stage, tier and SLA clock, escalation, drafts in "
                                       "review, customer verification and recent history.",
                           prefers_border=True)
    return apps


def extensions() -> list[Extension]:
    return [build()] if enabled() else []


def tool_meta(name: str) -> dict | None:
    """The `_meta` for a tool that has a card, or None. Tools stay registered through mcp_server's own
    wrapper (auth, error mapping); only the metadata comes from here."""
    uri = CARD_FOR.get(name)
    return {"ui": {"resourceUri": uri}} if uri and enabled() else None
