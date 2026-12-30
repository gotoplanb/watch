"""wt — drive Watch from the terminal, as any user (ADR-056). `wt --help` and `wt guide` explain
Watch itself; the command definitions and their help text live in parser.py.

Every call goes to the server's /api/ with that user's key, so it is authorized exactly as the
UI is. wt never touches the database.
"""
import json
import os
import re
import sys
import time
from importlib import resources
from pathlib import Path

from . import __version__, config, parser
from .http import ApiError, request

class Api:
    def __init__(self, server: str, user: str | None):
        self.server = server
        self.user = user

    def _headers(self):
        return {"Authorization": f"Bearer {config.key_for(self.server, self.user)}"}

    def url(self, path: str) -> str:
        return f"{self.server}/api/{path.lstrip('/')}"

    def get(self, path):
        return request("GET", self.url(path), headers=self._headers())

    def get_bytes(self, path) -> bytes:
        return request("GET", self.url(path), headers=self._headers(), raw_response=True)

    def send(self, method, path, body=None, files=None):
        return request(method, self.url(path), body=body, files=files, headers=self._headers())

    def webhook(self, path, body=None, raw=None):
        secret = {"X-Watch-Webhook-Secret": config.webhook_secret(self.server)}
        return request("POST", self.url(path), body=body, raw=raw, headers=secret)


def _parser():
    return parser.build()


def guide(topic: str) -> str:
    """A guide topic's text (packaged markdown; no server needed)."""
    topics = sorted(p.stem for p in resources.files("wt.guide").iterdir() if p.name.endswith(".md"))
    if topic not in topics:
        raise SystemExit(f"wt: no guide topic {topic!r}; topics: {', '.join(topics)}")
    return resources.files("wt.guide").joinpath(f"{topic}.md").read_text(encoding="utf-8")


def pairs(items) -> tuple[dict, dict]:
    """`key=value` → fields (JSON-parsed when it parses), `key=@path` → files to upload."""
    fields, files = {}, {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep:
            raise SystemExit(f"wt: expected key=value, got {item!r}")
        if value.startswith("@"):
            files.setdefault(key, []).append(value[1:])
            continue
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = value
        if key in fields:
            previous = fields[key] if isinstance(fields[key], list) else [fields[key]]
            fields[key] = [*previous, parsed]
        else:
            fields[key] = parsed
    return fields, files


def canonical_number(text: str) -> str:
    """`case-42` / `CASE-0042` → `CASE-0000-0042`, the server's stored form (ADR-069). Anything
    that isn't a CASE-/PRB- number (a UUID, say) passes through, upper-cased."""
    prefix, _, rest = text.strip().upper().partition("-")
    digits = rest.replace("-", "")
    if prefix not in ("CASE", "PRB") or not digits.isdigit():
        return text.strip().upper()
    high, low = divmod(int(digits), 10_000)
    return f"{prefix}-{high:04d}-{low:04d}"


def main(argv=None) -> int:
    args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    if getattr(args, "number", None):
        args.number = canonical_number(args.number)
    server = config.server_url(args.server)
    client = Api(server, args.user or os.environ.get("WT_AS"))
    try:
        return run(args, client) or 0
    except ApiError as exc:
        print(f"wt: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _feed(args, client: Api):
    """A customer's feed, with their wf_ key from a file (ADR-078/079), never a user's key."""
    try:
        key = Path(args.key_file).expanduser().read_text().strip()
    except OSError as exc:
        raise SystemExit(f"wt: can't read the feed key file: {exc.strerror}") from None
    auth = {"Authorization": f"Bearer {key}"}
    match args.feed_action:
        case "answer":
            body = {"request_id": args.request_id, "verdict": args.verdict, "details": args.details}
            _out(args, request("POST", client.url("feed/answers/"), body=body, headers=auth), _print_reply)
        case "message":
            body = {"case": canonical_number(args.case), "body": args.body}
            _out(args, request("POST", client.url("feed/messages/"), body=body, headers=auth), _print_reply)
        case _:
            after, limit = getattr(args, "after", 0), getattr(args, "limit", 50)
            _out(args, request("GET", client.url(f"feed/?after={after}&limit={limit}"), headers=auth), _print_feed)


def _print_reply(reply):
    what = (f"{reply['verify']} check: {reply['verdict'].replace('_', ' ')}" if reply["kind"] == "answer"
            else "message")
    print(f"Recorded on {reply['case']}: {what}.")


def _print_feed(reply):
    if not reply["updates"]:
        print(f"No updates on feed:{reply['feed']} after cursor {reply['next']}.")
    for update in reply["updates"]:
        print(f"[{update['cursor']}] {update['sent_at'][:16]} {update['case']} {update['service']} "
              f"({update['kind']})\n  {update['subject']}\n  {update['body']}")
        if update.get("request"):
            request = update["request"]
            if request.get("answered"):
                print(f"  ✓ you answered the {request['verify']} check: "
                      f"{request['answered']['verdict'].replace('_', ' ')} ({request['answered']['at'][:16]})")
            else:
                print(f"  → please verify {request['verify']}: "
                      f"wt feed --key-file … answer {request['request_id']} <verdict> \"what you saw\"")
    print(f"next: --after {reply['next']}" + (" (more waiting)" if reply["has_more"] else ""))


def _out(args, data, human):
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        human(data)


def run(args, client: Api):
    match args.command:
        case None:
            _parser().print_help()
        case "version":
            print(f"wt {__version__}")
        case "guide":
            print(guide(args.topic))
        case "whoami":
            _out(args, client.get("me"), lambda me: print(
                f"{me['username']} (id {me['id']}) tiers: {', '.join(me['tiers']) or 'none'}"
                f"{' staff' if me['is_staff'] else ''} on {client.server}"))
        case "users":
            for name in sorted(config.users(client.server)):
                print(name)
        case "key":
            config.set_key(client.server, args.username, args.key)
            print(f"Stored {args.username}'s key for {client.server}.")
        case "cases":
            query = "" if args.stage.lower() == "all" else f"stage={args.stage.lower()}"
            if args.tier:
                query += f"&current_tier={args.tier}"
            _out(args, client.get(f"cases/?{query.lstrip('&')}"), _print_cases)
        case "incidents":
            status = args.status.upper()
            query = {"OPEN": "stage=incident", "RESOLVED": "outcome=resolved"}.get(status, "")
            if args.tier:
                query += f"&current_tier={args.tier}"
            rows = client.get(f"cases/?{query.lstrip('&')}")
            if status == "ALL":
                rows = [row for row in rows if row.get("promoted_at")]
            _out(args, rows, _print_cases)
        case "assessments":
            path = f"cases/?assessment_status={args.status}" if args.status else "cases/?stage=assessing"
            _out(args, client.get(path), _print_cases)
        case "show":
            return _show(args, client)
        case "ack" | "escalate" | "resolve":
            body = {"reason": args.reason}
            if args.expect:
                body["expected_tier"] = args.expect.upper()
            case = client.send("POST", f"cases/{args.number}/{args.command}/", body)
            _out(args, case, lambda c: print(_case_line(c)))
        case "review":
            body = {"needed": not args.clear, "reason": args.reason}
            _out(args, client.send("POST", f"cases/{args.number}/review/", body),
                 lambda c: print(_case_line(c)))
        case "intake":
            body = {"source": args.source, "title": args.title,
                    "source_event_id": args.event_id, "payload": args.payload}
            _out(args, client.webhook("intake/webhook", body), lambda c: print(
                _case_line(c) + ("" if c["created"] else "  (existing, deduped)")))
        case "assess" | "signal":
            return _signal(args, client)
        case "email-in":
            raw = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
            reply = client.webhook("email/inbound", raw=(raw, "message/rfc822"))
            _out(args, reply, _print_email)
        case "wait":
            return _wait(args, client)
        case "new" | "do" | "note" | "comms" | "sme" | "remediations" | "rca" | "comm" \
                | "sme-respond" | "remediation" | "report" | "outbox" | "reviews" | "rules" | "areas" \
                | "heartbeats" | "maintenance":
            return _workspace(args, client)
        case "mode":
            _mode(args, client)
        case "hooks":
            _hooks(args, client)
        case "grade":
            _grade(args, client)
        case "autonomy":
            _autonomy(args, client)
        case "digest":
            reply = client.get("digest/")
            _out(args, reply, lambda r: print(_digest_text(r["digest"])))
        case "feed":
            _feed(args, client)
        case "link":
            body = {"other": canonical_number(args.other), "kind": args.kind}
            _out(args, client.send("POST", f"cases/{args.number}/links/", body),
                 lambda links: print("\n".join(f"{l['direction']:3} {l['kind']:12} {l['other']}" for l in links)))
        case "check":
            body = {"session_id": args.session or "", "user_id": args.subject_user or ""}
            _out(args, client.send("POST", "checks/session/", body), lambda r: print(
                f"{r['status']} {r['verdict'] or ''}".strip() + (f"  opened {r['case']}" if r["case"] else "")))
        case "env":
            if args.what == "status":
                _out(args, client.get(f"environments/{args.environment}/status/latest"),
                     lambda s: print(json.dumps(s, indent=2)))
            else:
                query = f"?special={args.special}" if args.special else ""
                _out(args, client.get(f"environments/{args.environment}/digests{query}"),
                     lambda rows: print("\n".join(json.dumps(r) for r in rows) or "No digests."))
        case "timers":
            _out(args, client.get("timers/"), _print_timers)
        case "timer":
            body = {"highway_seconds": duration(args.highway), "race_seconds": duration(args.race),
                    "reason": args.reason}
            _out(args, client.send("POST", f"timers/{args.key}/", body), lambda t: print(_timer_line(t)))
        case "api":
            reply = client.send(args.method.upper(), args.path, args.data)
            print(json.dumps(reply, indent=2) if not isinstance(reply, str) else reply)


def _signal(args, client):
    body = {"title": args.title, "signal": args.signal, "source": args.source,
            "customer": args.customer, "service": args.service, "supplier": args.supplier,
            "source_event_id": args.event_id, "payload": args.payload,
            "correlation_key": args.key, "state": "resolved" if args.resolved else "active",
            **({"evidence_url": args.url} if getattr(args, "url", "") else {})}
    path = "assessments/intake" if args.command == "assess" else "signals/intake"
    reply = client.webhook(path, body)
    rows = [reply] if args.command == "assess" else reply["cases"]
    def human(_):
        if "outcome" in reply:
            print(f"{reply['outcome']}")
        for row in rows:
            how = row.get("how", "created" if row["created"] else "existing")
            print(_case_line(row) + ("" if how == "created" else f"  ({how})"))

    _out(args, reply, human)


def _print_email(reply):
    print(f"{reply['outcome']}: {reply['reason']}")
    for row in reply["cases"]:
        print(_case_line(row) + ("" if row["created"] else "  (existing)"))


def _case_line(c) -> str:
    """number, stage, then the stage's state: tier (+ acked, review) for an incident, the
    assessment status while assessing, the outcome once it's over."""
    number = c.get("number") or c["id"]
    stage = c.get("stage", "")
    if stage == "incident":
        state = c.get("current_tier", "") + (" acked" if c.get("acknowledged_at") else "")
    elif stage == "assessing":
        state = c.get("assessment_status", "")
    else:
        state = c.get("outcome") or ""
    if c.get("needs_review") and stage == "incident":
        state += " review"
    return f"{number:15} {stage:9} {state:16} {c['title']}"


def _print_cases(rows):
    if not rows:
        print("No cases.")
    for row in rows:
        print(_case_line(row))


def _show(args, client):
    case = client.get(f"cases/{args.number}/")
    history = client.get(f"cases/{args.number}/history/")
    if args.json:
        print(json.dumps({**case, "history": history}, indent=2))
        return
    print(_case_line(case))
    for key in ("verdict", "confidence", "severity", "conclusion", "customer", "service",
                "supplier", "automation_state", "sla_deadline_at"):
        if case.get(key) not in (None, "", "unknown"):
            print(f"  {key:16} {case[key]}")
    for row in case.get("customer_verification") or []:
        checks = "; ".join(f"{kind} {_verdict(row[kind])}" for kind in ("impact", "recovery") if row.get(kind))
        print(f"  {'feed:' + row['feed']:16} {checks}")
    for route in case.get("routes") or []:
        print(f"  {'route:' + route['kind']:16} {route['state']} v{route['revision']}  {route['id']}  {route['summary']}")
    for lift in case.get("telemetry_lifts") or []:
        until = lift["ended_at"] or lift["hard_limit_at"]
        print(f"  {'quiet:' + lift['service']:16} {lift['state']} {lift['flag']} "
              f"{lift['previous'] or '(unset)'} -> {lift['lifted']} until {until[:16]}")
    for t in case.get("transitions", []):
        who = t.get("actor_name") or t["actor"]
        print(f"  {t['at'][:19]}  {t['from_status']}/{t['from_tier']} -> "
              f"{t['to_status']}/{t['to_tier']}  by {who}  {t['reason']}")
    for event in history:
        print(_event_line(event))


def _verdict(answer) -> str:
    """A customer's answer to one check: its verdict, or the server's 'asked, no answer yet'."""
    return answer["verdict"].replace("_", " ") if isinstance(answer, dict) else answer


def _status(case) -> str:
    """The engine's word for where a case's incident is: OPEN or RESOLVED."""
    return "RESOLVED" if case.get("resolved_at") else "OPEN"


def _matches(case, args) -> bool:
    return ((not args.tier or case.get("current_tier") == args.tier.upper())
            and (not args.status or _status(case) == args.status.upper())
            and (not args.stage or case.get("stage") == args.stage.lower())
            and (not args.acked or bool(case.get("acknowledged_at"))))


def _wait(args, client):
    deadline = time.monotonic() + args.timeout
    while True:
        case = client.get(f"cases/{args.number}/")
        if _matches(case, args):
            _out(args, case, lambda c: print(_case_line(c)))
            return 0
        if time.monotonic() >= deadline:
            print(f"wt: timed out after {args.timeout:g}s; now {_case_line(case)}",
                  file=sys.stderr)
            return 2
        time.sleep(args.interval)


# --- the assessment workspace (ADR-056) ----------------------------------------------------------

def _event_line(event) -> str:
    first = (event.get("body") or "").splitlines()[0] if event.get("body") else ""
    who = event.get("actor_name") or event["actor"]
    return f"  #{event['id']:<5} {event['occurred_at'][:19]}  {event['kind']:22} {who}: {first}"


def _print_action(result):
    for event in result["events"]:
        print(_event_line(event))
    print(f"{result['case']} {result['stage']} {result['assessment_status']}")


def _comm_line(c) -> str:
    return (f"{c['id']}  {c['state']:10} v{c['revision']}  {c['subject']}  "
            f"-> {', '.join(c['recipients'])}")


def _print_rows(rows, line, empty):
    if not rows:
        print(empty)
    for row in rows:
        print(line(row))


def _act(args, client, action, fields, files=None):
    path = f"cases/{args.number}/actions/{action}/"
    _out(args, client.send("POST", path, fields, files), _print_action)


def _comm(args, client):
    path = f"communications/{args.id}/"
    if not args.verb:
        _out(args, client.get(path), lambda c: (print(_comm_line(c)), print(), print(c["body"])))
        return
    fields, _ = pairs(args.pairs)
    if "expected_version" not in fields:  # what the page would have rendered
        fields["expected_version"] = client.get(path)["revision"]
    _out(args, client.send("POST", f"{path}{args.verb}/", fields), lambda c: print(_comm_line(c)))


SIMPLE_LISTS = {
    "comms": ("cases/{}/communications/", _comm_line, "No communications."),
    "sme": ("cases/{}/engagements/",
            lambda e: f"{e['id']}  {e['state']:12} {e['target'] or e['area']}  {e['reason']}",
            "No specialist engagements."),
    "remediations": ("cases/{}/remediations/",
                     lambda t: f"{t['id']}  {t['state']:12} {t['owner']:8} due {t['due_date']}"
                               f"  {t['title']}", "No corrective actions."),
    "reviews": ("communications/pending/",
                lambda c: f"{c['review_deadline'][:19]}  {c['case']}  {'AI ' if c['ai_drafted'] else ''}"
                          f"{c['id']}  {c['subject']}  -> {', '.join(c['recipients'])}",
                "No drafts waiting for review."),
    "outbox": ("outbox/", lambda r: f"{r['delivered_at'][:19]}  {r['case']}  v{r['version']}"
                                    f"  {r['subject']}", "Outbox is empty."),
    "heartbeats": ("heartbeats/", lambda h: f"{h['state']:8} {h['name']:20} limit "
                                            f"{h['max_silence_minutes']} min  last seen "
                                            f"{(h['last_seen_at'] or 'never')[:19]}",
                   "No sources are watched for silence."),
    "rules": ("diagnostic-rules/", lambda r: f"{r['id']:4} {r['provider']:10} {r['name']}",
              "No saved checks."),
    "areas": ("subject-areas/", lambda a: f"{a['id']:4} {a['name']}  ({', '.join(a['members'])})",
              "No subject areas."),
}


def _workspace(args, client):
    command = args.command
    if command in SIMPLE_LISTS:
        path, line, empty = SIMPLE_LISTS[command]
        rows = client.get(path.format(getattr(args, "number", "")))
        _out(args, rows, lambda r: _print_rows(r, line, empty))
    elif command == "new":
        body = {k: getattr(args, k) for k in ("title", "signal", "source", "customer", "service",
                                              "supplier")}
        _out(args, client.send("POST", "cases/", body), lambda c: print(_case_line(c)))
    elif command == "do":
        fields, files = pairs(args.pairs)
        _act(args, client, args.action, fields, files)
    elif command == "note":
        photos = {"photos": args.photo} if args.photo else None
        _act(args, client, "comment", {"body": args.body}, photos)
    elif command == "comm":
        _comm(args, client)
    elif command == "sme-respond":
        reply = client.send("POST", f"engagements/{args.id}/respond/",
                            {"action": args.verb, "body": args.body})
        _out(args, reply, lambda e: print(f"{e['id']}  {e['state']}"))
    elif command == "remediation":
        reply = client.send("POST", f"remediations/{args.id}/", pairs(args.pairs)[0])
        _out(args, reply, lambda t: print(f"{t['id']}  {t['state']}  {t['title']}"))
    elif command == "maintenance":
        _maintenance(args, client)
    elif command == "rca":
        _rca(args, client)
    elif command == "report":
        report = client.get(f"reports/?days={args.days}")
        print(json.dumps(report, indent=2))


def duration(text: str) -> int:
    """90s / 20m / 2h / 1d, or plain seconds."""
    match = re.fullmatch(r"(\d+)([smhd]?)", text.strip())
    if not match:
        raise SystemExit(f"wt: expected a duration like 20m or 2h, got {text!r}")
    return int(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]


def _span(seconds: int) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def _timer_line(t) -> str:
    return (f"{t['stage']:10} {t['key']:20} highway {_span(t['highway_seconds']):>5}  "
            f"race {_span(t['race_seconds']):>5}  {t['label']}")


def _print_timers(reply):
    print(f"mode: {reply['mode']}")
    for t in reply["timers"]:
        print(_timer_line(t))


def _digest_text(digest) -> str:
    if not digest:
        return "No T2 digest yet (one an hour while incidents are open at T2; none in race mode)."
    head = f"T2 digest {digest['created_at'][:16]}" + (f" to {digest['recipient']}" if digest.get("recipient") else "")
    return f"{head}\n{digest['body']}"


def _mode_line(status) -> str:
    if status["mode"] == "race":
        race = status["race"]
        line = f"RACE MODE since {race['started_at'][:16]} by {race['opened_by']}: {race['reason']}"
        return line + ("\n  still racing? (wt mode keep)" if race["still_racing_due"] else "")
    suggestion = status.get("suggestion")
    return "highway" + (f"\n  suggested race mode ({suggestion['id']}): {suggestion['reason']}" if suggestion else "")


def _autonomy_text(status) -> str:
    lines = [f"Triage autonomy (last {status['window_days']} days; widen at {status['min_graded']}+ graded, "
             f"{status['bar']:.0%}+ correct, no costly miss)"]
    for p in status["proposals"]:
        lines.append(f"  PROPOSAL {p['kind']} {p['verdict']} · {p['cell']} · {p['mode']} -> {', '.join(p['to'])}: {p['why']}")
    for o in status["overrides"]:
        lines.append(f"  override {o['id']}: {o['verdict']} · {o['cell']} · {o['mode']} {o['matrix_action']} -> no_action")
    for c in status["cells"]:
        costly = f" · {c['costly_misses']} costly" if c["costly_misses"] else ""
        lines.append(f"  {c['verdict']} · {c['cell']} · {c['mode']}: {c['correct']}/{c['graded']} correct{costly}"
                     f" · acts: {c['effective_action']} · {c['model']}")
    if not status["cells"]:
        lines.append("  no graded AI triage decisions yet")
    return "\n".join(lines)


def _autonomy(args, client):
    if args.verb == "show":
        reply = client.get("triage/autonomy/")
    else:
        if not (args.id and args.reason):
            raise SystemExit("wt: autonomy clear needs the override id and --reason")
        reply = client.send("POST", f"triage/autonomy/overrides/{args.id}/clear/", {"reason": args.reason})
    _out(args, reply, lambda s: print(_autonomy_text(s)))


def _mode(args, client):
    if args.verb == "show":
        reply = client.get("mode/")
    elif args.verb in ("race", "highway"):
        if not args.reason:
            raise SystemExit("wt: switching the mode needs --reason")
        reply = client.send("POST", "mode/", {"mode": args.verb, "reason": args.reason})
    elif args.verb == "keep":
        reply = client.send("POST", "mode/still-racing/", {})
    else:
        if not (args.id and args.reason):
            raise SystemExit("wt: mode dismiss needs the suggestion id and --reason")
        reply = client.send("POST", f"mode/suggestions/{args.id}/dismiss/", {"reason": args.reason})
    _out(args, reply, lambda s: print(_mode_line(s)))


def _rca_line(state) -> str:
    rows = [f"{state['case']} RCA: {state['state']}"]
    rows += [f"  {s['key']:22} {s['state']}" for s in state["sections"]]
    if state.get("finalize_blocked_by") and state["state"] != "final":
        rows.append(f"  before final: {', '.join(state['finalize_blocked_by'])}")
    return "\n".join(rows)


def _rca_reply(args, reply):
    def human(r):
        for key in ("applied", "approved", "drafted"):
            if r.get(key):
                print(f"{key}: {', '.join(r[key])}")
        for skip in r.get("skipped", []):
            print(f"skipped {skip['section']}: {skip['reason']}")
        print(_rca_line(r["rca"]))
    _out(args, reply, human)


def _hook_line(hook) -> str:
    filters = "".join(f" · {k}: {', '.join(v)}" for k, v in hook["filters"].items())
    line = f"{hook['id']}  {hook['url']}  {', '.join(hook['events'])}{filters}"
    for d in hook.get("recent_deliveries", []):
        line += f"\n    {d['at'][:19]} {d['event']} {d['status']}{' ' + str(d['status_code']) if d['status_code'] else ''}"
    return line


def _hooks(args, client):
    if args.verb == "list":
        _out(args, client.get("hooks/"), lambda r: print("\n".join(_hook_line(h) for h in r["hooks"]) or "No hooks."))
    elif args.verb == "events":
        _out(args, client.get("hooks/"), lambda r: print("\n".join(f"{k:22} {v}" for k, v in r["events"].items())))
    elif args.verb == "add":
        if not (args.url and args.secret):
            raise SystemExit("wt: hooks add needs --url and --secret")
        filters = dict(f.split("=", 1) for f in args.filter)
        body = {"url": args.url, "secret": args.secret, "events": args.event, "description": args.description,
                "filters": {k: v.split(",") for k, v in filters.items()}}
        _out(args, client.send("POST", "hooks/", body), lambda h: print(_hook_line(h)))
    else:
        if not args.id:
            raise SystemExit("wt: hooks remove needs the hook id")
        client.send("DELETE", f"hooks/{args.id}/", None)
        print(f"Removed {args.id}.")


def _grade_lines(record) -> str:
    lines = [f"{record['case']} fixed at {record['fixed_at_tier'] or '—'}: {record['resolve_reason'] or '(no resolve reason)'}"]
    for e in record["exits"]:
        mins = e["seconds_in_tier"] // 60
        grade = f" · graded {e['grade']['grade']}" if e.get("grade") else (" · needs judgment" if e["needs_judgment"] else "")
        lines.append(f"  #{e['id']} {e['from_tier']}→{e['to_tier']} by {e['by']} after {mins}m · {e['timing']}{grade}"
                     + (f"\n      why: {e['reason']}" if e["reason"] else ""))
    for d in record["triage_decisions"]:
        grade = f" · graded {d['grade']['grade']}" if d.get("grade") else ""
        lines.append(f"  triage {d['id']}: {d['verdict']} / {d['responsibility']} by {d['actor']}{grade}")
    if answer := record.get("answer"):
        mins = answer["seconds_to_answer"] // 60
        act = f", acted {answer['seconds_to_act'] // 60}m later" if answer["seconds_to_act"] is not None else ""
        lines.append(f"  answer by {answer['answered_by']} after {mins}m{act}:")
        for part, value in answer["given"].items():
            if value:
                graded = answer["grades"].get(part)
                lines.append(f"    {part} {value}" + (f" · graded {graded['grade']}" if graded else " · needs a grade"))
    return "\n".join(lines)


def _grade(args, client):
    base = f"cases/{args.number}"
    if not args.subject:
        _out(args, client.get(f"{base}/escalation-record/"), lambda r: print(_grade_lines(r)))
        return
    if not (args.id and args.grade and args.justification):
        raise SystemExit("wt: grade needs SUBJECT ID GRADE JUSTIFICATION; see `wt grade --help`")
    reply = client.send("POST", f"{base}/escalation-grades/", {
        "subject": args.subject, "subject_id": args.id, "grade": args.grade,
        "justification": args.justification, "assisted_by": args.assisted_by})
    _out(args, reply, lambda r: print(_grade_lines(r)))


def _rca(args, client):
    base, verb, rest = f"cases/{args.number}/rca", args.verb, args.args
    need = {"edit": 2, "comment": 2, "changes": 2, "legal": 1, "export": 1}
    if len(rest) < need.get(verb, 0):
        raise SystemExit(f"wt: rca {verb} needs {need[verb]} argument(s); see `wt rca --help`")
    if verb == "show":
        _out(args, client.get(f"{base}/"), lambda r: (print(r["markdown"]), print(_rca_line(r))))
    elif verb == "export":
        if not args.output:
            raise SystemExit("wt: rca export needs -o FILE")
        pdf = client.get_bytes(f"{base}/export/?version={rest[0]}")
        Path(args.output).write_bytes(pdf)
        print(f"Wrote {args.output} ({len(pdf)} bytes).")
    else:
        paths = {"draft": ("draft/", {}), "send": ("send/", {}), "finalize": ("finalize/", {}),
                 "apply": ("apply/", {"sections": rest or "all"}),
                 "approve": ("approve/", {"sections": rest or "all"}),
                 "legal": ("legal-clearance/", {"note": " ".join(rest)})}
        if verb in ("edit", "comment", "changes"):
            tail = {"edit": "", "comment": "comment/", "changes": "request-changes/"}[verb]
            path, body = f"sections/{rest[0]}/{tail}", {"body": " ".join(rest[1:])}
        else:
            path, body = paths[verb]
        _rca_reply(args, client.send("POST", f"{base}/{path}", body))


def when(text: str):
    """ISO 8601 as given, or +30m / +2h / +1d from now (UTC). Empty stays empty."""
    from datetime import UTC, datetime, timedelta

    match = re.fullmatch(r"\+(\d+)([mhd])", text.strip())
    if not match:
        return text.strip()
    unit = {"m": "minutes", "h": "hours", "d": "days"}[match.group(2)]
    return (datetime.now(UTC) + timedelta(**{unit: int(match.group(1))})).isoformat()


def _window_line(w) -> str:
    scope = " / ".join(filter(None, [w["supplier"], w["customer"], w["service"]]))
    ended = f"  (ended by {w['ended_by']})" if w.get("ended_by") else ""
    return f"#{w['id']:<4} {w['starts_at'][:16]} → {w['ends_at'][:16]}  {scope}: {w['reason']}{ended}"


def _maintenance(args, client):
    if args.verb == "end":
        if args.window is None:
            raise SystemExit("wt maintenance end needs a window id (see wt maintenance).")
        _out(args, client.send("POST", f"maintenance/{args.window}/end/", {}),
             lambda w: print(_window_line(w)))
        return
    if args.verb != "add":
        _out(args, client.get("maintenance/"),
             lambda rows: _print_rows(rows, _window_line, "No current or upcoming maintenance."))
        return
    body = {"supplier": args.supplier, "customer": args.customer, "service": args.service,
            "reason": args.reason, "ends_at": when(args.ends)}
    if args.starts:
        body["starts_at"] = when(args.starts)
    _out(args, client.send("POST", "maintenance/", body), lambda w: print(_window_line(w)))
