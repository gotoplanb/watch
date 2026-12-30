"""wt's command line: every command says what it means in Watch, not just what it calls.

Each command has a one-line summary (shown in `wt --help`), a description (what it does in the
lifecycle, who may run it, what changes, which ADR), and examples that paste into a terminal.
tests/test_help.py fails if any command lacks them.
"""
import argparse
import json
import textwrap

from . import actions

PAIRS_HELP = ("key=value fields. Values parse as JSON when they can (rule=2, auto_send=true, "
              "selected=[341,342]); key=@file uploads; repeating a key makes a list.")

TOP = """\
wt drives Watch, an incident intake and tiered-escalation platform, from the terminal.

Every command goes through the server's HTTP API as the user you name with --as, so it's
allowed or refused exactly as the web UI would be. wt never touches the database.

New to Watch? These need no server:
  wt guide                 how Watch works, by topic (start here)
  wt guide tour            a hands-on walkthrough
  wt <command> --help      what a command means, who may run it, examples

Setup against a local server: make dev; make cli-install; make cli-keys
"""

TOP_EPILOG = """\
examples:
  wt guide lifecycle
  wt --as t1a cases
  wt intake "cpu high on web-2" --event-id e1
  wt --as t1a escalate CASE-0000-0042 --expect T1 --reason "needs T2"
  wt --as t1a do CASE-0000-0007 promote reason="customer impact"

environment: WT_AS (default user), WT_SERVER (default server), WT_WEBHOOK_SECRET (non-local intake)
exit codes:  0 ok, 1 refused by the server (reason printed), 2 `wt wait` timed out
"""


def _command(sub, name, summary, description, examples):
    """Add a subcommand with its explanation and examples (both required: see tests/test_help.py)."""
    epilog = "examples:\n" + "\n".join(f"  {line}" for line in examples)
    return sub.add_parser(name, help=summary, description=_wrap(f"{summary}\n\n{description}"),
                          epilog=epilog, formatter_class=argparse.RawDescriptionHelpFormatter)


def _wrap(text: str, width: int = 92) -> str:
    """Wrap prose paragraphs; leave pre-formatted blocks (any paragraph with its own line breaks)."""
    return "\n\n".join(p if "\n" in p else textwrap.fill(p, width) for p in text.split("\n\n"))


def build() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wt", description=TOP, epilog=TOP_EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--server", help="local (default, http://localhost:8010) or a URL. Env: WT_SERVER.")
    p.add_argument("--as", dest="user", metavar="USER",
                   help="Act as this user (keys from `make cli-keys`). Env: WT_AS.")
    p.add_argument("--json", action="store_true", help="Print the server's reply as JSON.")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")
    _learning(sub)
    _identity(sub)
    _incidents(sub)
    _signals(sub)
    _workspace(sub)
    _mode(sub)
    _digest(sub)
    _feed(sub)
    _link(sub)
    _check(sub)
    _env(sub)
    _autonomy(sub)
    _grade(sub)
    _hooks(sub)
    _timers(sub)
    _raw(sub)
    return p


def _learning(sub):
    guide = _command(
        sub, "guide", "How Watch works, by topic. Needs no server.",
        "Short explanations of Watch's model and the reasons behind it, each pointing to the "
        "decisions (ADRs) in watch-adrs.md. Without a topic, prints the overview and the topic list.",
        ["wt guide", "wt guide lifecycle", "wt guide tour"])
    guide.add_argument("topic", nargs="?", default="overview")
    _command(sub, "version", "Print wt's version.", "The CLI's own version, not the server's. Use it when reporting a problem with wt.",
             ["wt version"])


def _identity(sub):
    _command(sub, "whoami", "Who --as is on the server, and their tiers.",
             "Asks the server which user the key belongs to and which tiers they hold. Tiers decide "
             "what they may act on: an incident whose current tier is theirs or lower (ADR-008).",
             ["wt --as t2a whoami"])
    _command(sub, "users", "The users wt has keys for on this server.",
             "Lists the keys in ~/.config/wt/keys.json for --server. Locally they're written by "
             "`make cli-keys`; rerun it after reseeding or rotating keys.", ["wt users"])
    key = _command(sub, "key", "Store a user's key for a non-local server.",
                   "Each person has a personal key (wm_...) on their settings page in the web UI. "
                   "It grants exactly what their own login grants (ADR-030, ADR-056).",
                   ["wt --server https://watch.example key set dave wm_12_abcd..."])
    key.add_argument("action", choices=["set"])
    key.add_argument("username")
    key.add_argument("key")


def _incidents(sub):
    cases = _command(sub, "cases", "List cases (open by default).",
                     "A case is one occurrence from the first signal to the closed review (ADR-069). "
                     "Its stage is assessing (are customers affected?), incident (worked through "
                     "T1 → T2 → T3 on a clock), review (the RCA) or closed. Each line: number, stage, "
                     "the stage's state (tier, assessment status or outcome), title.",
                     ["wt --as t1a cases", "wt --as t1a cases --stage incident --tier T2",
                      "wt --as t2a cases --stage review", "wt --as t1a cases --stage all"])
    cases.add_argument("--stage", default="open",
                       help="open (assessing or incident), assessing, incident, review, closed, all")
    cases.add_argument("--tier", help="T1, T2 or T3")

    inc = _command(sub, "incidents", "List cases at the incident stage (open by default).",
                   "Incidents are confirmed customer impact being worked through tiers T1 → T2 → T3 "
                   "on a clock (ADR-007). A shortcut for `wt cases --stage incident`; --status "
                   "RESOLVED lists resolved ones (in review or closed).",
                   ["wt --as t1a incidents", "wt --as t1a incidents --tier T2",
                    "wt --as t1a incidents --status ALL"])
    inc.add_argument("--status", default="OPEN", help="OPEN, RESOLVED or ALL")
    inc.add_argument("--tier", help="T1, T2 or T3")

    show = _command(sub, "show", "One case (CASE-...), with its history.",
                    "The case at any stage: its fields, the tier transitions (who moved it, when, "
                    "and why, including automatic escalations by the clock, system:auto-escalation), "
                    "and its full history with ids (#342), which `wt do ... curate` uses.",
                    ["wt --as t1a show CASE-0000-0042", "wt --as t1a --json show CASE-0000-0042"])
    show.add_argument("number")

    _incident_action(sub, "ack", "Acknowledge: \"I've got this.\" The clock keeps running.",
                     "Records who acknowledged and when. It does NOT stop the tier's clock: an "
                     "acknowledged incident still escalates when its deadline passes. Acknowledging "
                     "is not progress (ADR-007). It doesn't page anyone.")
    _incident_action(sub, "escalate", "Move the incident to the next tier.",
                     "Ends this tier's clock, starts the next tier's (default 15 → 30 → 60 minutes) "
                     "and assigns the next tier's on-call (ADR-007, ADR-012). With paging enabled "
                     "(the paging_enabled flag; off in local dev) they're paged (ADR-013), and with "
                     "handoff_brief on, a brief is posted for them (ADR-040). Escalate for authority; "
                     "to get someone's "
                     "knowledge instead, engage a specialist (`wt guide specialists`).")
    _incident_action(sub, "resolve", "Resolve the incident, from any tier.",
                     "Ends the incident stage and its clock; no timer is left running (ADR-007). A "
                     "case marked for review moves to review (the RCA); otherwise it closes "
                     "(ADR-069). A person resolves incidents: a monitor's recovery never does "
                     "(ADR-059).")

    review = _command(sub, "review", "Mark a case for review (the RCA), or clear the mark.",
                      "Review is chosen, not automatic (ADR-069): T2 or T3 marks a case, at any "
                      "point while it's an incident or after it closed (it then moves to review). "
                      "Escalation to T3 marks it automatically, and only T3 can clear that mark.",
                      ["wt --as t2a review CASE-0000-0042 --reason \"customer-visible\"",
                       "wt --as t3a review CASE-0000-0042 --clear --reason \"minor after all\""])
    review.add_argument("number")
    review.add_argument("--clear", action="store_true", help="Clear the mark instead of setting it.")
    review.add_argument("--reason", default="", help="Recorded on the case's history.")

    wait = _command(sub, "wait", "Poll a case until every given condition holds.",
                    "For scripts: waits for a tier, a stage, a status (OPEN or RESOLVED) or an "
                    "acknowledgement instead of sleeping blindly. Exits 2 on timeout, printing the "
                    "case's state.",
                    ["wt --as t2a wait CASE-0000-0042 --tier T2 --timeout 120",
                     "wt --as t1a wait CASE-0000-0042 --status RESOLVED",
                     "wt --as t2a wait CASE-0000-0042 --stage review"])
    wait.add_argument("number")
    wait.add_argument("--tier")
    wait.add_argument("--status", help="OPEN or RESOLVED")
    wait.add_argument("--stage", help="assessing, incident, review or closed")
    wait.add_argument("--acked", action="store_true")
    wait.add_argument("--timeout", type=float, default=60, help="seconds (default 60)")
    wait.add_argument("--interval", type=float, default=1, help="seconds between polls")


def _incident_action(sub, verb, summary, description):
    act = _command(sub, verb, summary,
                   description + "\n\nWho may: anyone holding the incident's current tier or "
                   "higher (ADR-008). Others are refused with 403.",
                   [f"wt --as t1a {verb} CASE-0000-0042 --expect T1 --reason \"...\""])
    act.add_argument("number")
    act.add_argument("--reason", default="", help="Recorded on the history; read by the next tier.")
    act.add_argument("--expect", metavar="TIER",
                     help="Refuse (409) unless the incident is still at TIER, so two people acting "
                     "at once can't both succeed.")


def _signal_fields(cmd):
    cmd.add_argument("title")
    cmd.add_argument("--signal", required=True, help="What was observed.")
    cmd.add_argument("--source", default="wt", help="Where it came from (e.g. sumo, uptimerobot).")
    cmd.add_argument("--customer", default="")
    cmd.add_argument("--service", default="")
    cmd.add_argument("--supplier", default="", help="A supplier fans out to its dependents.")
    cmd.add_argument("--event-id", default="", help="The source's id for this event (dedupe).")
    cmd.add_argument("--payload", default="{}", type=json.loads, help="The raw source body, as JSON.")


def _signals(sub):
    intake = _command(sub, "intake", "Open a case straight at the incident stage (skips assessment).",
                      "The direct path for sources trusted enough to skip assessment: it opens a "
                      "case at the incident stage, at T1, and starts its clock. The same event id while the incident is "
                      "open is a duplicate; after it's resolved, it opens a new one (ADR-009). Most "
                      "signals should use `wt signal` instead (ADR-054). Uses the intake secret, "
                      "not a user.",
                      ["wt intake \"cpu high on web-2\" --source sumo --event-id e1"])
    intake.add_argument("title")
    intake.add_argument("--source", default="wt")
    intake.add_argument("--event-id", default="", help="Same id twice = duplicate while open.")
    intake.add_argument("--payload", default="{}", type=json.loads)

    signal = _command(sub, "signal", "Send a signal: it becomes assessment(s), not an incident.",
                      "The main intake path (ADR-054). A signal is a question: are customers "
                      "affected? It opens an assessment per customer and service concerned; a "
                      "supplier signal fans out to everything depending on that supplier. A matching "
                      "policy then runs diagnostic checks on our own telemetry. A customer/service "
                      "that already has an open assessment gets the signal as evidence there instead "
                      "of a second one (ADR-060). With --key, a re-fire or recovery of the same "
                      "condition attaches to the assessment working it (ADR-059). With --url, a "
                      "cited status page is screenshotted as evidence (ADR-060). Uses the intake "
                      "secret, not a user.",
                      ["wt signal \"Square API down\" --signal \"HTTP 503\" --supplier Square "
                       "--key monitor-778",
                       "wt signal \"Square API up\" --signal \"HTTP 200\" --supplier Square "
                       "--key monitor-778 --resolved",
                       "wt signal \"Square degraded\" --signal \"elevated errors\" --supplier Square "
                       "--url https://status.example.com/incidents/abc"])
    _signal_fields(signal)
    signal.add_argument("--key", default="",
                        help="Correlation key: the source's stable id for the condition (e.g. the "
                        "monitor id).")
    signal.add_argument("--url", default="",
                        help="A status page the signal cites. Recorded; screenshotted as evidence if "
                        "its host is on the status-page allow-list (ADR-060).")
    signal.add_argument("--resolved", action="store_true",
                        help="The source reports recovery: opens nothing, records it on the open "
                        "assessment and reruns its checks. Never resolves an incident.")

    assess = _command(sub, "assess", "Open exactly one assessment from a signal (no fan-out).",
                      "Like `wt signal` but always opens the single assessment described, without "
                      "supplier fan-out or correlation. Uses the intake secret.",
                      ["wt assess \"p99 latency\" --signal \"p99 > 2s\" --customer \"Example Gateway\""])
    _signal_fields(assess)
    assess.add_argument("--key", default="", help="Stored for later correlation.")
    assess.add_argument("--resolved", action="store_true", help=argparse.SUPPRESS)

    email = _command(sub, "email-in", "Deliver a raw email (.eml) as inbound mail.",
                     "Posts the message exactly as the cloud email receiver (SES) will (ADR-058). "
                     "The outcome is a new signal (the sender's address or domain picks the customer "
                     "or supplier), a reply added to the assessment it answers, or ignored "
                     "(auto-reply, bounce, our own mail, a repeat) with the reason. Attachments "
                     "become evidence; unverified senders are marked.",
                     ["wt email-in message.eml", "cat message.eml | wt email-in -"])
    email.add_argument("file", help="An .eml file, or - for stdin.")


def _workspace(sub):
    _command(sub, "assessments", "List cases at the assessing stage.",
             "Assessing is a case's first stage: the signal is checked for customer impact before "
             "anyone is paged for an incident (ADR-054, ADR-069). Statuses: new, investigating, "
             "monitoring, no_issue, promoted. A shortcut for `wt cases --stage assessing`.",
             ["wt --as t1a assessments", "wt --as t1a assessments --status monitoring"]
             ).add_argument("--status")

    new = _command(sub, "new", "Open a case by hand (assessing), owned by you.",
                   "What a responder does from the web UI's 'new assessment' page: you become its "
                   "owner, and any matching policy starts its checks.",
                   ["wt --as t1a new \"checkout errors\" --signal \"5xx up\" --customer \"Example Gateway\""])
    new.add_argument("title")
    new.add_argument("--signal", required=True, help="What was observed.")
    new.add_argument("--source", default="operator",
                     choices=["operator", "customer", "supplier", "monitor"])
    for field in ("customer", "service", "supplier"):
        new.add_argument(f"--{field}", default="")

    do = _command(sub, "do", "Run any workspace action on a case.",
                  "The assessment workspace, action by action: the same forms, rules and history "
                  "as the web page (ADR-055, ADR-056).\n\n" + actions.reference(),
                  ["wt --as t1a do CASE-0000-0007 evidence summary=\"5xx 4%\" result=\"4% for 10m\"",
                   "wt --as t1a do CASE-0000-0007 conclusion verdict=degraded confidence=high reason=\"sustained\"",
                   "wt --as t1a do CASE-0000-0007 promote reason=\"customer impact\"",
                   "wt --as t1a do CASE-0000-0007 engage area=1 reason=\"processor expertise\""])
    do.add_argument("number")
    do.add_argument("action", choices=list(actions.ACTIONS), metavar="ACTION")
    do.add_argument("pairs", nargs="*", help=PAIRS_HELP)

    note = _command(sub, "note", "Add a note, and photos, to a case's history.",
                    "Shortcut for `wt do ... comment`. Text and photos are saved together as one "
                    "event, or not at all.",
                    ["wt --as t1a note CASE-0000-0007 \"dashboard: https://grafana.example/d/x\"",
                     "wt --as t1a note CASE-0000-0007 \"the error\" --photo shot.png"])
    note.add_argument("number")
    note.add_argument("body", nargs="?", default="")
    note.add_argument("--photo", action="append", default=[], help="Image file; repeatable.")

    _communications(sub)
    _specialists_and_rca(sub)

    report = _command(sub, "report", "Reporting summary: assessments, incidents, outcomes.",
                      "Counts assessments and incidents separately, so incident response times are "
                      "measured from promotion, not from the first signal (ADR-054).",
                      ["wt --as t1a report --days 7"])
    report.add_argument("--days", type=int, default=30)
    _command(sub, "rules", "Saved diagnostic checks, with ids.",
             "Queries against our own telemetry (Prometheus, Sumo Logic), or one-off HTTP checks "
             "of an endpoint such as a supplier's API (ADR-063), that policies run automatically "
             "and responders run on demand.", ["wt --as t1a rules",
                                                            "wt --as t1a do CASE-0000-0007 query rule=2"])
    maint = _command(sub, "maintenance", "List current and upcoming maintenance windows, plan one, or end one.",
                     "A third party's planned work, a supplier's or a customer's (ADR-064); our own "
                     "planned work is race mode (wt mode). Signals in scope still open or "
                     "attach to assessments, annotated with the window, but automatic promotion is "
                     "held until it ends; degradation inside it is monitored and rechecked just after. "
                     "Ending a window early (or cancelling one not yet started) rechecks what it was "
                     "holding right away. A window is scoped, not a mode: it runs during highway or race. "
                     "A supplier window covers every customer/service that depends on that supplier. "
                     "Times are ISO 8601 or relative (+30m, +2h, +1d); --from defaults to now.",
                     ["wt --as t1a maintenance",
                      "wt --as t1a maintenance add --supplier Square --until +2h --reason \"Square upgrade\"",
                      "wt --as t1a maintenance add --customer \"Example Gateway\" --service checkout "
                      "--from 2026-11-20T02:00:00Z --until 2026-11-20T04:00:00Z --reason \"DB migration\"",
                      "wt --as t1a maintenance end 3"])
    maint.add_argument("verb", nargs="?", choices=["add", "end"])
    maint.add_argument("window", nargs="?", type=int, help="With end: the window id (from wt maintenance).")
    for field in ("supplier", "customer", "service"):
        maint.add_argument(f"--{field}", default="")
    maint.add_argument("--from", dest="starts", default="", help="ISO time or +duration (default now)")
    maint.add_argument("--until", dest="ends", default="", help="ISO time or +duration")
    maint.add_argument("--reason", default="", help="What the planned work is.")
    _command(sub, "heartbeats", "Monitoring sources watched for silence, and their state.",
             "Alert-only monitors are quiet when all is well, so a broken webhook looks like good "
             "news. A watched source proves it's alive via its heartbeat URL or any signal; silence "
             "past its limit opens an assessment (ADR-062). States: ok, waiting (never heard from), "
             "silent.", ["wt --as t1a heartbeats"])
    _command(sub, "areas", "Specialist subject areas and their members, with ids.",
             "Knowledge groups such as Payments, separate from tiers (ADR-052).",
             ["wt --as t1a areas", "wt --as t1a do CASE-0000-0007 engage area=1 reason=\"...\""])


def _communications(sub):
    _command(sub, "comms", "A case's communications.",
             "Each line: id, state (review, sent, suppressed, expired), revision, subject, "
             "recipients. See `wt guide communications`.", ["wt --as t1a comms CASE-0000-0007"]
             ).add_argument("number")
    comm = _command(sub, "comm", "Read a communication, or edit / send / suppress it.",
                    "Drafts wait in a review window before going out. Editing makes a new revision "
                    "and doesn't extend any deadline. send and suppress act on the revision you "
                    "name (expected_version, default: the current one); a stale one is refused with "
                    "409 (ADR-055). Delivery is a local outbox today.",
                    ["wt --as t1a comm <id>",
                     "wt --as t1a comm <id> edit subject=\"Update\" body=\"...\" recipients=ops@example.com",
                     "wt --as t1a comm <id> send",
                     "wt --as t1a comm <id> suppress reason=\"duplicate\""])
    comm.add_argument("id")
    comm.add_argument("verb", nargs="?", choices=["edit", "send", "suppress"])
    comm.add_argument("pairs", nargs="*", help=PAIRS_HELP)
    _command(sub, "reviews", "Drafts waiting for a person, soonest deadline first.",
             "Every communication in its review window across open cases: who drafted it (the assistant or a "
             "person), who it goes to, and when the window closes. Watch keeps the clock; act before the "
             "deadline with `wt comm <id> edit|send|suppress`. The same as MCP list_pending_reviews.",
             ["wt --as t1a reviews"])
    _command(sub, "outbox", "Communications delivered to the local outbox.",
             "Local delivery receipts. Nothing reaches a real mailbox until SES is set up (ADR-058).",
             ["wt --as t1a outbox"])


def _specialists_and_rca(sub):
    _command(sub, "sme", "A case's specialist engagements.",
             "Each line: id, state, who was paged, why. See `wt guide specialists`.",
             ["wt --as t1a sme CASE-0000-0007"]).add_argument("number")
    respond = _command(sub, "sme-respond", "As the paged specialist: acknowledge, then complete.",
                       "Only the paged person (or a member of the paged area, or an administrator) "
                       "can respond. Completing needs a note of what you did. Neither changes the "
                       "incident's tier or clock (ADR-052).",
                       ["wt --as t3a sme-respond <id> ack",
                        "wt --as t3a sme-respond <id> complete --body \"failed over the processor\""])
    respond.add_argument("id")
    respond.add_argument("verb", choices=["ack", "complete"])
    respond.add_argument("--body", default="", help="What you did (needed to complete).")

    rca = _command(sub, "rca", "Work a case's RCA: show it, draft, edit, approve, finalize, export.",
                   "The RCA is ten sections, each with a state (empty, ai_draft, drafted, "
                   "changes_requested, approved). T2 or T3 drafts and edits; only T3 approves, requests "
                   "changes and finalizes, which needs every section approved and the incident "
                   "resolved (#79). Verbs: show (default), draft, edit SECTION TEXT, apply [SECTION…], "
                   "comment SECTION TEXT, send, approve [SECTION…], changes SECTION TEXT, finalize, "
                   "legal NOTE, export internal|external -o FILE. See `wt guide rca`.",
                   ["wt --as t2a rca CASE-0000-0007", "wt --as t2a rca CASE-0000-0007 draft",
                    "wt --as t2a rca CASE-0000-0007 apply", "wt --as t2a rca CASE-0000-0007 edit root_cause \"...\"",
                    "wt --as t3a rca CASE-0000-0007 approve", "wt --as t3a rca CASE-0000-0007 finalize",
                    "wt --as t2a rca CASE-0000-0007 export external -o rca.pdf"])
    rca.add_argument("number")
    rca.add_argument("verb", nargs="?", default="show",
                     choices=["show", "draft", "edit", "apply", "comment", "send", "approve", "changes",
                              "finalize", "legal", "export"])
    rca.add_argument("args", nargs="*", help="section key and text, sections, a note, or a version")
    rca.add_argument("-o", "--output", help="where export writes the PDF")
    _command(sub, "remediations", "A case's corrective actions.",
             "Each line: id, state, owner, due date, title.", ["wt --as t1a remediations CASE-0000-0007"]
             ).add_argument("number")
    fix = _command(sub, "remediation", "Update a corrective action.",
                   "state is open, in_progress or done; done needs a verification of how it was "
                   "checked. Its owner may update it, as may anyone who can act on the case.", ["wt --as t2a remediation <id> state=done verification=\"canary live\""])
    fix.add_argument("id")
    fix.add_argument("pairs", nargs="+", help=PAIRS_HELP)


def _hooks(sub):
    hooks = _command(sub, "hooks", "List, add or remove hooks on case life-cycle events (admins add/remove).",
                     "A hook POSTs an event (case.opened, case.promoted, case.escalated, case.resolved, "
                     "case.closed, mode.race.opened, …; `wt hooks events` lists them) to a URL, HMAC-signed, "
                     "optionally only for cases matching filters on source, service, customer, severity, "
                     "tier or stage. Hooks react; they never change the case. Failed deliveries retry with "
                     "backoff (ADR-073).",
                     ["wt --as admin hooks", "wt --as admin hooks events",
                      "wt --as admin hooks add --url https://example.test/watch --secret <16+ chars> "
                      "--event case.promoted --event case.resolved --filter source=sumo --filter severity=P1,P2",
                      "wt --as admin hooks remove <id>"])
    hooks.add_argument("verb", nargs="?", default="list", choices=["list", "events", "add", "remove"])
    hooks.add_argument("id", nargs="?")
    hooks.add_argument("--url", default="")
    hooks.add_argument("--secret", default="")
    hooks.add_argument("--event", action="append", default=[])
    hooks.add_argument("--filter", action="append", default=[], help="field=value[,value]")
    hooks.add_argument("--description", default="")


def _grade(sub):
    grade = _command(sub, "grade", "Escalation correctness: show the record, or record a grade.",
                     "After an incident resolves, review how it was escalated (ADR-050). Timing is measured "
                     "for you: on_time, late (a person escalated after 80% of the tier's limit) or unattended "
                     "(the clock or unanswered nudges escalated it). Judgment is a conversation, usually with "
                     "an AI assistant following the `grade_escalations` MCP prompt: a person's escalation is "
                     "warranted, premature or undetermined; a triage decision is correct, missed or "
                     "undetermined; each part of the first answer (responsibility, impact, fault_domain) is "
                     "correct, missed or undetermined, once the case is closed. Grades are append-only; T2 or T3 records them. Reports show per-tier rates; "
                     "you see your own grades on your settings page.",
                     ["wt --as t2a grade CASE-0000-0042",
                      "wt --as t2a grade CASE-0000-0042 escalation 381 warranted \"the fix needed a DB failover T1 can't run\"",
                      "wt --as t2a grade CASE-0000-0042 triage <id> missed \"called real impact a false positive\" --assisted-by claude",
                      "wt --as t2a grade CASE-0000-0042 answer impact missed \"said low; a third of users were affected\""])
    grade.add_argument("number")
    grade.add_argument("subject", nargs="?", choices=["escalation", "triage", "answer"])
    grade.add_argument("id", nargs="?")
    grade.add_argument("grade", nargs="?")
    grade.add_argument("justification", nargs="?")
    grade.add_argument("--assisted-by", default="")


def _digest(sub):
    _command(sub, "digest", "The latest T2 digest.",
             "Once an hour while incidents are open at T2, the assistant writes a digest for the T2 on call: "
             "which incidents moved in the last hour and which stalled. It's emailed to them when they have an "
             "address, and shown here and on the incident list. None in race mode (ADR-051, ADR-053).",
             ["wt --as t2a digest"])


def _feed(sub):
    feed = _command(sub, "feed", "Read a customer's status feed, as that customer.",
                    "A status feed carries the updates Watch sent to a customer: a communication whose "
                    "recipients include feed:<name>, once it is sent (ADR-078). The customer reads it with "
                    "their own wf_ key, never a user's: the key file comes from `manage.py feed_key <name> "
                    "--write <file>`. Pass back the printed cursor with --after to see only newer updates. "
                    "The same feed is the list_status_updates tool over MCP.\n\n"
                    "The customer also writes back (ADR-079): an update may carry a request to verify impact "
                    "or recovery, which they answer after checking their own systems, and they can send a "
                    "message on any case from their feed. Both land in the case history as customer-reported "
                    "evidence; Watch's replies are reviewed communications.",
                    ["wt feed --key-file ~/.config/watch/feed-acme.key",
                     "wt feed --key-file ~/.config/watch/feed-acme.key read --after 12",
                     "wt feed --key-file ~/.config/watch/feed-acme.key answer <request_id> affected \"checkout errors at 4%\"",
                     "wt feed --key-file ~/.config/watch/feed-acme.key message CASE-0000-0042 \"is search affected too?\""])
    feed.add_argument("--key-file", required=True, help="File holding the feed's wf_ key.")
    actions = feed.add_subparsers(dest="feed_action", metavar="ACTION")
    read = actions.add_parser("read", help="The updates sent to this feed (the default).")
    read.add_argument("--after", type=int, default=0, help="Only updates after this cursor.")
    read.add_argument("--limit", type=int, default=50, help="At most this many (1-100).")
    answer = actions.add_parser("answer", help="Answer a verification request from an update.")
    answer.add_argument("request_id", help="The update's request_id.")
    answer.add_argument("verdict", help="impact: affected | not_affected; recovery: recovered | still_affected.")
    answer.add_argument("details", nargs="?", default="", help="What you saw.")
    message = actions.add_parser("message", help="Send the Watch team a message on a case from this feed.")
    message.add_argument("case", help="CASE-… number from an update.")
    message.add_argument("body")


def _link(sub):
    link = _command(sub, "link", "Link a case to another case or a problem.",
                    "Records how two records relate, on both histories: relates_to, caused_by, duplicate_of "
                    "or blocks. The same as MCP link_cases. Prints the case's links.",
                    ["wt --as t2a link CASE-0000-0042 CASE-0000-0040 --kind caused_by"])
    link.add_argument("number")
    link.add_argument("other", help="CASE-… or PRB-…")
    link.add_argument("--kind", default="relates_to",
                      choices=["relates_to", "caused_by", "duplicate_of", "blocks"])


def _check(sub):
    check = _command(sub, "check", "Run a Session Check for a session or a user.",
                     "Looks for error spans for a session correlation id, or a customer/user id, in the trace "
                     "backend (ADR-022). A failing check may open a case at the incident stage (ADR-036); its "
                     "number is printed. The same as MCP run_session_check.",
                     ["wt --as t1a check --session 4f1c-…", "wt --as t1a check --user cust-881"])
    who = check.add_mutually_exclusive_group(required=True)
    who.add_argument("--session", help="A session correlation id.")
    who.add_argument("--user", dest="subject_user", help="A customer or user id.")  # `user` is --as


def _env(sub):
    env = _command(sub, "env", "An environment's ops status and digests.",
                   "What the pipeline last reported for an environment (ADR-028): its latest status, or its "
                   "digest history. The same as MCP get_environment_status and list_environment_digests.",
                   ["wt --as t2a env status staging", "wt --as t2a env digests staging --special true"])
    env.add_argument("what", choices=["status", "digests"])
    env.add_argument("environment")
    env.add_argument("--special", choices=["true", "false"], help="digests: only special ones, or only routine.")


def _autonomy(sub):
    auto = _command(sub, "autonomy", "What the triage assistant may act on, earned from its grades.",
                    "Per matrix entry (verdict, cell, mode): the assistant's graded record over 30 days, "
                    "whether it may act there, and any proposals. Widening is only ever proposed: 20+ graded "
                    "decisions at 95%+ correct, no costly miss, and an eval baseline on the same model and "
                    "prompt; a person enacts it as a PR to triage-matrix.yaml. A costly miss (it acted, and "
                    "the decision was graded missed) narrows the entry at once; T3 clears that with a reason "
                    "(ADR-076). Grades come from `wt grade`.",
                    ["wt --as t2a autonomy", "wt --as t3a autonomy clear <override-id> --reason \"prompt fixed in #91\""])
    auto.add_argument("verb", nargs="?", default="show", choices=["show", "clear"])
    auto.add_argument("id", nargs="?", help="the override id, for clear")
    auto.add_argument("--reason", default="")


def _mode(sub):
    mode = _command(sub, "mode", "Show or switch the operating mode (highway / race).",
                    "Highway is the default. Race mode is for releases and other high-risk windows: "
                    "deadlines tighten (`wt timers`) and triage's false positives need a person. T2 or T3 "
                    "switches it, both ways, with a reason everyone sees; it never switches itself. After "
                    "a few hours T2/T3 are asked \"still racing?\" (`keep`). Triage may suggest race mode; "
                    "starting it accepts the suggestion, `dismiss` declines with why (ADR-053).",
                    ["wt --as t1a mode", "wt --as t2a mode race --reason \"release 2026.48\"",
                     "wt --as t2a mode keep", "wt --as t2a mode highway --reason \"rolled back; healthy 30m\"",
                     "wt --as t2a mode dismiss <id> --reason \"known flaky test\""])
    mode.add_argument("verb", nargs="?", default="show", choices=["show", "race", "highway", "keep", "dismiss"])
    mode.add_argument("id", nargs="?", help="the suggestion id, for dismiss")
    mode.add_argument("--reason", default="")


def _timers(sub):
    _command(sub, "timers", "Every deadline, with its highway and race value.",
             "Watch runs on deadlines at every stage of a case: the assessment SLA (pages T2), the "
             "tier limits, communication windows, rechecks, specialist acknowledgement, the RCA SLOs. "
             "Race mode uses each timer's race value (#77). Each line: stage, key, highway, race, name.",
             ["wt --as t1a timers"])
    timer = _command(sub, "timer", "Change a timer (admins only; the reason is audited).",
                     "Applies the next time that timer starts; running deadlines keep their value.",
                     ["wt --as admin timer assessment_sla --highway 20m --race 10m --reason \"agreed with ops\""])
    timer.add_argument("key")
    timer.add_argument("--highway", required=True, help="e.g. 20m, 2h, 90s")
    timer.add_argument("--race", required=True, help="e.g. 10m")
    timer.add_argument("--reason", required=True)


def _raw(sub):
    api = _command(sub, "api", "Call any /api/ path directly.",
                   "For anything without a dedicated command. Uses --as's key; prints the JSON.",
                   ["wt --as admin api \"cases/?stage=incident&current_tier=T3\"",
                    "wt --as t1a api -X POST cases/CASE-0000-0042/ack/ -d '{\"reason\": \"x\"}'"])
    api.add_argument("-X", dest="method", default="GET")
    api.add_argument("-d", dest="data", type=json.loads, help="JSON body")
    api.add_argument("path")
