"""The surface registry: every capability on the API, MCP and the `wt` CLI (Dave, 2026-12-21: "API, MCP
and CLI all exhaustively tested for parity"; ADR-056/068, ADR-080).

One row per capability names its API route (the URL name, `name:METHOD` when one route serves several
capabilities, `case-actions:<action>` for a workspace action), its MCP tool and its `wt` command. A
surface that doesn't offer a capability is either EXEMPT, with the reason, or a known GAP.
`test_surface_parity.py` holds this to the code: every MCP tool, API route and `wt` command must appear
here; every row must cover all three surfaces or say why not; and GAPS is a ratchet, failing both on a
new gap and on a gap that has been closed but is still listed.
"""
from dataclasses import dataclass, field

API, MCP, WT = "api", "mcp", "wt"
SURFACES = (API, MCP, WT)

M2M = "machine-to-machine intake with a shared secret; a person or assistant opens a case with open_case / wt new"
VENDOR = "a vendor adapter (ADR-065): the vendor calls it; people never do"
PUBLIC = "the public status page's unauthenticated surface (ADR-027), not an operator action"
PROBE = "a health or status probe for load balancers and the status page"
CLIENT = "a wt convenience that runs in the client (config, waiting, help); nothing on the server"
OPS_INGEST = "environment telemetry posted by a pipeline (ADR-028), not an operator action"


@dataclass(frozen=True)
class Capability:
    name: str
    api: str = ""
    mcp: str = ""
    wt: str = ""
    exempt: dict = field(default_factory=dict)  # surface -> reason

    def on(self, surface: str) -> str:
        return getattr(self, surface)


def _workspace(action: str, tool: str, wt: str = "") -> Capability:
    return Capability(f"workspace.{action}", api=f"case-actions:{action}", mcp=tool, wt=wt or f"do {action}")


CAPABILITIES = [
    # --- cases ---
    Capability("case.list", api="case-list:GET", mcp="list_cases", wt="cases"),
    Capability("case.create", api="case-list:POST", mcp="open_case", wt="new"),
    Capability("case.detail", api="case-detail", mcp="get_case", wt="show"),
    Capability("case.history", api="case-history", mcp="get_case", wt="show"),
    Capability("case.ack", api="case-ack", mcp="acknowledge", wt="ack"),
    Capability("case.escalate", api="case-escalate", mcp="escalate", wt="escalate"),
    Capability("case.resolve", api="case-resolve", mcp="resolve", wt="resolve"),
    Capability("case.review", api="case-review", mcp="mark_for_review", wt="review"),
    Capability("case.communications", api="case-communications", mcp="list_communications", wt="comms"),
    Capability("case.engagements", api="case-engagements", mcp="get_case", wt="sme"),
    Capability("case.remediations", api="case-remediations", mcp="get_rca", wt="remediations"),
    Capability("case.link", api="case-links", mcp="link_cases", wt="link"),
    Capability("case.escalation_record", api="case-escalation-record", mcp="get_escalation_record", wt="grade"),
    Capability("case.escalation_grade", api="case-escalation-grades", mcp="record_escalation_grade", wt="grade"),
    # --- the workspace actions (one API route, one MCP tool each, `wt do`) ---
    _workspace("comment", "add_note", "note"),
    _workspace("evidence", "add_evidence"),
    _workspace("conclusion", "conclude"),
    _workspace("monitor", "monitor"),
    _workspace("no_issue", "close_no_issue"),
    _workspace("promote", "promote"),
    _workspace("retry_automation", "retry"),
    _workspace("retry_engine", "retry"),
    _workspace("email", "draft_communication"),
    _workspace("operation", "record_action"),
    _workspace("attachment", "attach_evidence"),
    _workspace("query", "run_check"),
    _workspace("engage", "engage_specialist"),
    _workspace("curate", "curate_rca"),
    _workspace("rca", "update_rca"),
    _workspace("remediation", "add_corrective_action"),
    _workspace("context", "set_severity"),
    _workspace("claim", "take_ownership"),
    _workspace("answer", "answer_case"),
    _workspace("route", "decide_route"),
    _workspace("telemetry", "lift_telemetry"),
    # --- communications, engagements, corrective actions ---
    Capability("communication.detail", api="api-communication", mcp="get_communication", wt="comm"),
    Capability("communication.edit", api="api-communication-action:edit", mcp="edit_communication", wt="comm edit"),
    Capability("communication.send", api="api-communication-action:send", mcp="send_communication", wt="comm send"),
    Capability("communication.suppress", api="api-communication-action:suppress", mcp="suppress_communication",
               wt="comm suppress"),
    Capability("communication.pending", api="api-communications-pending", mcp="list_pending_reviews", wt="reviews"),
    Capability("outbox", api="api-outbox", mcp="list_outbox", wt="outbox"),
    Capability("engagement.respond", api="api-engagement-respond", mcp="respond_to_engagement", wt="sme-respond"),
    Capability("remediation.update", api="api-remediation", mcp="update_corrective_action", wt="remediation"),
    # --- the RCA ---
    Capability("rca.get", api="case-rca", mcp="get_rca", wt="rca"),
    Capability("rca.draft", api="case-rca-draft", mcp="draft_rca", wt="rca draft"),
    Capability("rca.apply", api="case-rca-apply", mcp="apply_rca_drafts", wt="rca apply"),
    Capability("rca.section", api="case-rca-section", mcp="edit_rca_section", wt="rca edit"),
    Capability("rca.comment", api="case-rca-comment", mcp="comment_rca_section", wt="rca comment"),
    Capability("rca.request_changes", api="case-rca-request-changes", mcp="request_rca_changes", wt="rca request-changes"),
    Capability("rca.approve", api="case-rca-approve", mcp="approve_rca_sections", wt="rca approve"),
    Capability("rca.send", api="case-rca-send", mcp="send_rca_to_t3", wt="rca send"),
    Capability("rca.finalize", api="case-rca-finalize", mcp="finalize_rca", wt="rca finalize"),
    Capability("rca.legal_clearance", api="case-rca-legal-clearance", mcp="record_legal_clearance", wt="rca legal"),
    Capability("rca.export", api="case-rca-export", mcp="export_rca", wt="rca export"),
    # --- reference data, settings, modes ---
    Capability("rules", api="api-diagnostic-rules", mcp="list_saved_checks", wt="rules"),
    Capability("subject_areas", api="api-subject-areas", mcp="list_subject_areas", wt="areas"),
    Capability("timers", api="api-timers", mcp="get_timers", wt="timers"),
    Capability("timer.update", api="api-timer", mcp="set_timer", wt="timer"),
    Capability("mode.status", api="api-mode:GET", mcp="get_operating_mode", wt="mode"),
    Capability("mode.switch", api="api-mode:POST", mcp="switch_mode", wt="mode race"),
    Capability("mode.still_racing", api="api-mode-still-racing", mcp="keep_racing", wt="mode still-racing"),
    Capability("mode.dismiss", api="api-mode-dismiss", mcp="dismiss_race_suggestion", wt="mode dismiss"),
    Capability("autonomy.status", api="api-triage-autonomy", mcp="get_triage_autonomy", wt="autonomy"),
    Capability("autonomy.clear", api="api-triage-autonomy-clear", mcp="clear_autonomy_override", wt="autonomy clear"),
    Capability("digest", api="api-t2-digest", mcp="get_t2_digest", wt="digest"),
    Capability("hooks.list", api="api-hooks:GET", mcp="list_hooks", wt="hooks"),
    Capability("hooks.add", api="api-hooks:POST", mcp="add_hook", wt="hooks add"),
    Capability("hooks.remove", api="api-hook", mcp="remove_hook", wt="hooks remove"),
    Capability("reports", api="api-reports", mcp="get_report", wt="report"),
    Capability("maintenance.list", api="api-maintenance:GET", mcp="list_maintenance", wt="maintenance"),
    Capability("maintenance.plan", api="api-maintenance:POST", mcp="plan_maintenance", wt="maintenance plan"),
    Capability("maintenance.end", api="api-maintenance-end", mcp="end_maintenance", wt="maintenance end"),
    Capability("whoami", api="me", mcp="whoami", wt="whoami"),
    Capability("session_check", api="checks-session", mcp="run_session_check", wt="check"),
    Capability("heartbeats.list", api="heartbeats", mcp="list_heartbeats", wt="heartbeats"),
    # --- status feeds (ADR-078/079), as the feed subscriber ---
    Capability("feed.read", api="api-feed", mcp="list_status_updates", wt="feed read"),
    Capability("feed.answer", api="api-feed-answers", mcp="answer_request", wt="feed answer"),
    Capability("feed.message", api="api-feed-messages", mcp="send_message", wt="feed message"),
    # --- machine-to-machine and public routes: API only, by design ---
    Capability("intake.webhook", api="intake-webhook", wt="intake", exempt={MCP: M2M}),
    Capability("intake.assessment", api="assessment-intake", wt="assess", exempt={MCP: M2M}),
    Capability("intake.signal", api="signal-intake", wt="signal", exempt={MCP: M2M}),
    Capability("intake.email", api="email-inbound", wt="email-in", exempt={MCP: M2M}),
    Capability("signal.uptimerobot", api="signal-uptimerobot", exempt={MCP: VENDOR, WT: VENDOR}),
    Capability("signal.alertmanager", api="signal-alertmanager", exempt={MCP: VENDOR, WT: VENDOR}),
    Capability("signal.sumo", api="signal-sumo", exempt={MCP: VENDOR, WT: VENDOR}),
    Capability("signal.statuspage", api="signal-statuspage", exempt={MCP: VENDOR, WT: VENDOR}),
    Capability("heartbeat.ping", api="heartbeat", exempt={MCP: VENDOR, WT: VENDOR}),
    Capability("checks.webhook", api="checks-webhook", exempt={MCP: M2M, WT: M2M}),
    Capability("public.report_incident", api="report-incident", exempt={MCP: PUBLIC, WT: PUBLIC}),
    Capability("public.report_check", api="report-check", exempt={MCP: PUBLIC, WT: PUBLIC}),
    Capability("env.status_ingest", api="env-status-ingest", exempt={MCP: OPS_INGEST, WT: OPS_INGEST}),
    Capability("env.digest_ingest", api="env-digest-ingest", exempt={MCP: OPS_INGEST, WT: OPS_INGEST}),
    Capability("env.status_latest", api="env-status-latest", mcp="get_environment_status", wt="env status"),
    Capability("env.digests", api="env-digests", mcp="list_environment_digests", wt="env digests"),
    Capability("webhook_echo", api="webhook-echo",
               exempt={MCP: "a local sink for testing outbound hooks", WT: "a local sink for testing outbound hooks"}),
    Capability("health", api="health", exempt={MCP: PROBE, WT: PROBE}),
    Capability("status", api="status", exempt={MCP: PROBE, WT: PROBE}),
    Capability("status.stream", api="status-stream", exempt={MCP: PROBE, WT: PROBE}),
    Capability("api_root", api="api-root",
               exempt={MCP: "DRF's browsable index of the API", WT: "DRF's browsable index of the API"}),
    # --- wt conveniences that run in the client ---
    Capability("wt.guide", wt="guide", exempt={API: CLIENT, MCP: CLIENT}),
    Capability("wt.version", wt="version", exempt={API: CLIENT, MCP: CLIENT}),
    Capability("wt.users", wt="users", exempt={API: CLIENT, MCP: CLIENT}),
    Capability("wt.key", wt="key", exempt={API: CLIENT, MCP: CLIENT}),
    Capability("wt.wait", wt="wait", exempt={API: "polls the case detail route", MCP: "polls get_case"}),
    Capability("wt.api", wt="api", exempt={API: "sends any API request", MCP: CLIENT}),
    Capability("wt.incidents", wt="incidents", exempt={API: "the case list, filtered to incidents",
                                                       MCP: "list_cases(stage=incident)"}),
    Capability("wt.assessments", wt="assessments", exempt={API: "the case list, filtered to assessments",
                                                           MCP: "list_cases(stage=assessing)"}),
]

# Known gaps, by capability: surfaces that should offer it but don't yet. A ratchet: the parity test
# fails on a gap not listed here, and on a listed gap that has been closed.
GAPS: dict[str, set[str]] = {}


def gaps() -> set[tuple[str, str]]:
    """GAPS as (capability, surface) pairs."""
    return {(name, surface) for name, missing in GAPS.items() for surface in missing}
