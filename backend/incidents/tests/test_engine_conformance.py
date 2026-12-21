"""The TLA+ model's interface constants match the code (ADR-080).

EscalationEngine.tla models people acting through the API, MCP and the wt CLI at once, and the
*SeesTier constants say which of them carry the tier their caller saw. TLC proves ActedOnWhatWasSeen
only with all three TRUE, so this test makes TRUE mean true: each must hold of the real interface.
`make verify-engine` runs this before TLC, so the model can't pass on a surface the code doesn't match.
"""
import inspect
import re
import sys
from pathlib import Path

from incidents import mcp_server
from incidents.serializers import ActionSerializer

REPO = Path(__file__).resolve().parents[3]
CFG = REPO / "escalation" / "spec" / "EscalationEngine.cfg"


def _constants() -> dict:
    found = dict(re.findall(r"^\s*(\w+)\s*=\s*(TRUE|FALSE)", CFG.read_text(), re.M))
    return {name: value == "TRUE" for name, value in found.items()}


def _wt_parser():
    sys.path.insert(0, str(REPO / "cli" / "src"))
    from wt import parser
    return parser.build()


def _api_sees_tier() -> bool:
    return "expected_tier" in ActionSerializer().fields


def _mcp_sees_tier() -> bool:
    return all("expected_tier" in inspect.signature(getattr(mcp_server, tool)).parameters
               for tool in ("acknowledge", "escalate", "resolve"))


def _cli_sees_tier() -> bool:
    subcommands = next(a for a in _wt_parser()._actions if a.dest == "command").choices
    return all(any("--expect" in action.option_strings for action in subcommands[verb]._actions)
               for verb in ("ack", "escalate", "resolve"))


def test_the_model_says_every_interface_carries_the_tier_seen():
    constants = _constants()
    assert {k: constants[k] for k in ("ApiSeesTier", "McpSeesTier", "CliSeesTier")} == {
        "ApiSeesTier": True, "McpSeesTier": True, "CliSeesTier": True}


def test_the_model_matches_each_interface():
    constants = _constants()
    assert constants["ApiSeesTier"] == _api_sees_tier(), "API ack/escalate/resolve and expected_tier"
    assert constants["McpSeesTier"] == _mcp_sees_tier(), "MCP acknowledge/escalate/resolve and expected_tier"
    assert constants["CliSeesTier"] == _cli_sees_tier(), "wt ack/escalate/resolve and --expect"
