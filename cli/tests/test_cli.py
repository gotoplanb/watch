"""wt against a fake Watch server: the right paths, headers and bodies go out, and replies print."""
import json
import stat
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from wt import cli, config

INCIDENT = {"id": "u-1", "number": "CASE-0000-0042", "stage": "incident", "current_tier": "T1",
            "acknowledged_at": None, "title": "cpu high", "sla_deadline_at": None,
            "resolved_at": None, "promoted_at": "2026-11-16T09:59:00Z", "needs_review": False,
            "transitions": [{"at": "2026-11-16T10:00:00Z", "from_status": "OPEN", "from_tier": "T1",
                             "to_status": "OPEN", "to_tier": "T2", "actor": "7", "reason": "r"}]}
ASSESSMENT = {"id": "a-1", "number": "CASE-0000-0007", "stage": "assessing",
              "assessment_status": "investigating", "title": "latency", "promoted_at": None,
              "verdict": "", "confidence": 0.5, "created": True}


class Fake:
    def __init__(self):
        self.calls = []
        self.replies = {}

    def reply(self, method, path, status=200, body=None):
        self.replies[(method, path)] = (status, body)


@pytest.fixture
def server(tmp_path, monkeypatch):
    fake = Fake()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            is_json = self.headers.get("Content-Type", "").startswith("application/json")
            body = json.loads(raw) if raw and is_json else (raw or None)
            fake.calls.append((self.command, self.path, dict(self.headers), body))
            status, reply = fake.replies.get((self.command, self.path), (404, {"detail": "nope"}))
            payload = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_DELETE = _serve

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_port}"
    monkeypatch.setenv("WT_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("WT_SERVER", url)
    monkeypatch.delenv("WT_AS", raising=False)
    monkeypatch.delenv("WT_WEBHOOK_SECRET", raising=False)
    config.set_key(url, "t1a", "wm_1_abc")
    fake.url = url
    yield fake
    httpd.shutdown()


def test_whoami_sends_the_users_key(server, capsys):
    server.reply("GET", "/api/me", body={"id": 1, "username": "t1a", "tiers": ["T1"],
                                         "is_staff": False})
    assert cli.main(["--as", "t1a", "whoami"]) == 0
    assert server.calls[0][2]["Authorization"] == "Bearer wm_1_abc"
    assert "t1a (id 1) tiers: T1" in capsys.readouterr().out


def test_wt_as_env_and_missing_user(server, monkeypatch):
    with pytest.raises(SystemExit, match="say who to act as"):
        cli.main(["whoami"])
    with pytest.raises(SystemExit, match="no key for 'ghost'"):
        cli.main(["--as", "ghost", "whoami"])
    monkeypatch.setenv("WT_AS", "t1a")
    server.reply("GET", "/api/me", body={"id": 1, "username": "t1a", "tiers": [],
                                         "is_staff": True})
    assert cli.main(["whoami"]) == 0


def test_incidents_filters_and_listing(server, capsys):
    server.reply("GET", "/api/cases/?stage=incident&current_tier=T2", body=[INCIDENT])
    server.reply("GET", "/api/cases/?", body=[ASSESSMENT])
    server.reply("GET", "/api/cases/?outcome=resolved", body=[])
    cli.main(["--as", "t1a", "incidents", "--tier", "T2"])
    cli.main(["--as", "t1a", "incidents", "--status", "all"])  # assessing-only cases drop out
    cli.main(["--as", "t1a", "incidents", "--status", "resolved"])
    out = capsys.readouterr().out
    assert "CASE-0000-0042  incident  T1" in out
    assert out.count("No cases.") == 2


def test_cases_by_stage_and_review(server, capsys):
    server.reply("GET", "/api/cases/?stage=open", body=[ASSESSMENT, {**INCIDENT, "needs_review": True,
                                                                     "acknowledged_at": "x"}])
    server.reply("GET", "/api/cases/?stage=review&current_tier=T2", body=[])
    server.reply("GET", "/api/cases/?", body=[])
    server.reply("GET", "/api/cases/?stage=assessing", body=[ASSESSMENT])
    server.reply("POST", "/api/cases/CASE-0000-0042/review/", body={**INCIDENT, "stage": "review",
                                                               "outcome": "resolved"})
    cli.main(["--as", "t1a", "cases"])
    cli.main(["--as", "t1a", "cases", "--stage", "review", "--tier", "T2"])
    cli.main(["--as", "t1a", "cases", "--stage", "all"])
    cli.main(["--as", "t1a", "assessments"])
    cli.main(["--as", "t1a", "review", "case-0042", "--clear", "--reason", "minor"])
    assert server.calls[-1][3] == {"needed": False, "reason": "minor"}
    out = capsys.readouterr().out
    assert "CASE-0000-0007  assessing investigating" in out
    assert "CASE-0000-0042  incident  T1 acked review" in out
    assert "CASE-0000-0042  review    resolved" in out


def test_action_posts_reason_and_expected_tier(server, capsys):
    escalated = {**INCIDENT, "current_tier": "T2"}
    server.reply("POST", "/api/cases/CASE-0000-0042/escalate/", body=escalated)
    argv = ["--as", "t1a", "escalate", "CASE-0000-0042", "--expect", "t1", "--reason", "why"]
    assert cli.main(argv) == 0
    assert server.calls[0][3] == {"reason": "why", "expected_tier": "T1"}
    assert "T2" in capsys.readouterr().out


def test_api_error_exits_1_with_detail(server, capsys):
    server.reply("POST", "/api/cases/CASE-0000-0042/resolve/", 403, {"detail": "requires T2"})
    assert cli.main(["--as", "t1a", "resolve", "CASE-0000-0042"]) == 1
    assert "HTTP 403: requires T2" in capsys.readouterr().err


def test_intake_uses_webhook_secret_not_a_user(server, monkeypatch, capsys):
    monkeypatch.setenv("WT_WEBHOOK_SECRET", "s3cret")
    server.reply("POST", "/api/intake/webhook", 200, {**INCIDENT, "created": False})
    assert cli.main(["intake", "cpu high", "--event-id", "e1"]) == 0
    _, _, headers, body = server.calls[0]
    assert headers["X-Watch-Webhook-Secret"] == "s3cret"
    assert "Authorization" not in headers
    assert body["source_event_id"] == "e1"
    assert "(existing, deduped)" in capsys.readouterr().out


def test_webhook_secret_from_cli_keys_beats_the_local_default(server, monkeypatch):
    monkeypatch.delenv("WT_WEBHOOK_SECRET", raising=False)
    config.keys_path().parent.mkdir(parents=True, exist_ok=True)
    config.keys_path().write_text(json.dumps({"webhook_secrets": {"http://localhost:8010": "stored"}}))
    assert config.webhook_secret("http://localhost:8010") == "stored"
    monkeypatch.setenv("WT_WEBHOOK_SECRET", "env-wins")
    assert config.webhook_secret("http://localhost:8010") == "env-wins"


def test_webhook_secret_needed_off_local(server):
    with pytest.raises(SystemExit, match="WT_WEBHOOK_SECRET"):
        cli.main(["intake", "x"])


def test_assess_and_signal(server, monkeypatch, capsys):
    monkeypatch.setenv("WT_WEBHOOK_SECRET", "s")
    server.reply("POST", "/api/assessments/intake", 201, ASSESSMENT)
    server.reply("POST", "/api/signals/intake", 200,
                 {"outcome": "correlated", "cases": [{**ASSESSMENT, "created": False,
                                                            "how": "correlated"}]})
    cli.main(["assess", "latency", "--signal", "p99", "--customer", "acme"])
    cli.main(["signal", "latency", "--signal", "p99", "--key", "m-1", "--resolved",
              "--url", "https://status.example.com/x"])
    assert server.calls[0][3]["customer"] == "acme"
    sent = server.calls[1][3]
    assert (sent["correlation_key"], sent["state"]) == ("m-1", "resolved")
    assert sent["evidence_url"] == "https://status.example.com/x"
    out = capsys.readouterr().out
    assert "CASE-0000-0007  assessing investigating    latency" in out
    assert "correlated" in out
    assert "(correlated)" in out


def test_show_incident_and_assessment(server, capsys):
    server.reply("GET", "/api/cases/CASE-0000-0042/", body=INCIDENT)
    server.reply("GET", "/api/cases/CASE-0000-0042/history/", body=[])
    server.reply("GET", "/api/cases/CASE-0000-0007/", body=ASSESSMENT)
    server.reply("GET", "/api/cases/CASE-0000-0007/history/", body=[
        {"id": 9, "occurred_at": "2026-11-16T10:00:00Z", "kind": "note", "actor": "t1a",
         "body": "a\nb"}])
    cli.main(["--as", "t1a", "show", "CASE-0000-0042"])
    cli.main(["--as", "t1a", "show", "case-0007"])
    out = capsys.readouterr().out
    assert "OPEN/T1 -> OPEN/T2  by 7  r" in out
    assert "note" in out and "t1a: a" in out
    cli.main(["--as", "t1a", "--json", "show", "CASE-0000-0007"])
    assert json.loads(capsys.readouterr().out)["history"][0]["kind"] == "note"


def test_wait_until_and_timeout(server, capsys):
    server.reply("GET", "/api/cases/CASE-0000-0042/", body=INCIDENT)
    assert cli.main(["--as", "t1a", "wait", "CASE-0000-0042", "--tier", "T1", "--status", "open",
                     "--stage", "incident"]) == 0
    code = cli.main(["--as", "t1a", "wait", "CASE-0000-0042", "--acked", "--timeout", "0.05",
                     "--interval", "0.01"])
    assert code == 2
    assert "timed out" in capsys.readouterr().err


def test_api_raw(server, capsys):
    server.reply("POST", "/api/cases/CASE-0000-0042/ack/", body={"ok": True})
    body = '{"reason":"x"}'
    cli.main(["--as", "t1a", "api", "-X", "post", "cases/CASE-0000-0042/ack/", "-d", body])
    assert server.calls[0][3] == {"reason": "x"}
    assert json.loads(capsys.readouterr().out) == {"ok": True}


def test_key_set_and_users(server, capsys):
    cli.main(["key", "set", "t2a", "wm_2_x"])
    cli.main(["users"])
    assert capsys.readouterr().out.splitlines()[-2:] == ["t1a", "t2a"]
    assert stat.S_IMODE(config.keys_path().stat().st_mode) == 0o600


def test_server_names(monkeypatch, tmp_path):
    monkeypatch.delenv("WT_SERVER", raising=False)
    monkeypatch.delenv("WT_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("WT_CONFIG_DIR", str(tmp_path))  # never the real ~/.config/wt, which holds secrets
    assert config.server_url(None) == "http://localhost:8010"
    assert config.server_url("https://x/") == "https://x"
    with pytest.raises(SystemExit):
        config.server_url("bogus")
    assert config.webhook_secret("http://localhost:8010") == config.LOCAL_WEBHOOK_SECRET


# --- workspace commands ---------------------------------------------------------------------------

RESULT = {"case": "CASE-0000-0007", "stage": "incident", "assessment_status": "promoted",
          "events": [{"id": 5, "kind": "incident_promoted", "actor": "t1a", "actor_name": "t1a",
                      "body": "Promoted", "occurred_at": "2026-11-16T10:00:00Z"}]}
COMM = {"id": "c-1", "state": "review", "revision": 2, "subject": "Update", "body": "Hello",
        "recipients": ["ops@example.test"]}


def test_pairs_parse_json_lists_and_files():
    fields, files = cli.pairs(["a=1", "b=true", "c=hello world", "s=1", "s=2", "f=@x.png"])
    assert fields == {"a": 1, "b": True, "c": "hello world", "s": [1, 2]}
    assert files == {"f": ["x.png"]}
    with pytest.raises(SystemExit, match="key=value"):
        cli.pairs(["oops"])


def test_do_posts_fields_and_prints_new_events(server, capsys):
    server.reply("POST", "/api/cases/CASE-0000-0007/actions/promote/", body=RESULT)
    assert cli.main(["--as", "t1a", "do", "case-0007", "promote", "reason=impact"]) == 0
    assert server.calls[0][3] == {"reason": "impact"}
    out = capsys.readouterr().out
    assert "#5" in out and "incident_promoted" in out
    assert "CASE-0000-0007 incident promoted" in out


def test_note_uploads_photos_as_multipart(server, tmp_path):
    photo = tmp_path / "shot.png"
    photo.write_bytes(b"\x89PNG\r\n\x1a\nexample")
    path = "/api/cases/CASE-0000-0007/actions/comment/"
    server.reply("POST", path, body={**RESULT, "events": []})
    assert cli.main(["--as", "t1a", "note", "CASE-0000-0007", "look", "--photo", str(photo)]) == 0
    _, _, headers, body = server.calls[0]
    assert headers["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'name="photos"; filename="shot.png"' in body and b"look" in body


def test_new_assessment(server, capsys):
    server.reply("POST", "/api/cases/", 201, ASSESSMENT)
    cli.main(["--as", "t1a", "new", "latency", "--signal", "p99", "--customer", "acme"])
    assert server.calls[0][3]["customer"] == "acme"
    assert "CASE-0000-0007" in capsys.readouterr().out


def test_comm_show_and_send_with_current_version(server, capsys):
    server.reply("GET", "/api/communications/c-1/", body=COMM)
    server.reply("POST", "/api/communications/c-1/send/", body={**COMM, "state": "sent"})
    cli.main(["--as", "t1a", "comm", "c-1"])
    cli.main(["--as", "t1a", "comm", "c-1", "send"])
    assert server.calls[-1][3] == {"expected_version": 2}
    out = capsys.readouterr().out
    assert "Hello" in out and "sent" in out


def test_lists_and_rca(server, capsys):
    server.reply("GET", "/api/cases/CASE-0000-0007/communications/", body=[COMM])
    server.reply("GET", "/api/cases/CASE-0000-0007/engagements/", body=[])
    server.reply("GET", "/api/cases/CASE-0000-0007/rca/", body={**RCA, "markdown": "# RCA — CASE-0000-0007"})
    server.reply("GET", "/api/subject-areas/", body=[{"id": 1, "name": "Pay", "members": ["t3a"]}])
    for argv in (["comms", "CASE-0000-0007"], ["sme", "CASE-0000-0007"], ["rca", "CASE-0000-0007"], ["areas"]):
        assert cli.main(["--as", "t1a", *argv]) == 0
    out = capsys.readouterr().out
    assert "c-1  review" in out and "No specialist engagements." in out
    assert "# RCA — CASE-0000-0007" in out and "Pay  (t3a)" in out


def test_sme_respond_remediation_and_report(server, capsys):
    acked = {"id": "g-1", "state": "acknowledged"}
    server.reply("POST", "/api/engagements/g-1/respond/", body=acked)
    server.reply("POST", "/api/remediations/r-1/", body={"id": "r-1", "state": "done",
                                                         "title": "x"})
    server.reply("GET", "/api/reports/?days=7", body={"days": 7})
    config.set_key(server.url, "t3a", "wm_3_x")
    cli.main(["--as", "t3a", "sme-respond", "g-1", "ack"])
    cli.main(["--as", "t3a", "remediation", "r-1", "state=done"])
    cli.main(["--as", "t3a", "report", "--days", "7"])
    assert server.calls[0][3] == {"action": "ack", "body": ""}
    assert server.calls[1][3] == {"state": "done"}
    out = capsys.readouterr().out
    assert "acknowledged" in out and '"days": 7' in out


def test_error_lists_form_fields_and_html_titles():
    from wt.http import ApiError
    err = ApiError(400, {"detail": "Check the fields.",
                         "errors": {"verdict": [{"message": "Not a choice."}]}})
    assert "verdict: Not a choice." in str(err)
    assert str(ApiError(404, "<html><title>Page not found</title></html>")) == \
        "HTTP 404: Page not found"


def test_email_in_posts_the_raw_message(server, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WT_WEBHOOK_SECRET", "s")
    eml = tmp_path / "m.eml"
    eml.write_bytes(b"From: a@b.example\r\nSubject: hi\r\n\r\nbody")
    server.reply("POST", "/api/email/inbound", 201, {"outcome": "signal", "reason": "new signal",
                                                     "cases": [ASSESSMENT]})
    assert cli.main(["email-in", str(eml)]) == 0
    _, _, headers, body = server.calls[0]
    assert headers["Content-Type"] == "message/rfc822"
    assert body == eml.read_bytes()
    out = capsys.readouterr().out
    assert "signal: new signal" in out and "CASE-0000-0007" in out


def test_maintenance_list_and_add_with_relative_times(server, capsys):
    window = {"id": 3, "supplier": "Square", "customer": "", "service": "", "reason": "upgrade",
              "starts_at": "2026-11-20T02:00:00Z", "ends_at": "2026-11-20T04:00:00Z"}
    server.reply("GET", "/api/maintenance/", body=[window])
    server.reply("POST", "/api/maintenance/", 201, window)
    cli.main(["--as", "t1a", "maintenance"])
    cli.main(["--as", "t1a", "maintenance", "add", "--supplier", "Square", "--until", "+2h",
              "--from", "2026-11-20T02:00:00Z", "--reason", "upgrade"])
    sent = server.calls[-1][3]
    assert sent["starts_at"] == "2026-11-20T02:00:00Z"
    assert sent["ends_at"].endswith("+00:00")
    assert "Square: upgrade" in capsys.readouterr().out
    assert cli.when("") == ""
    server.reply("POST", "/api/maintenance/3/end/", body={**window, "ended_by": "t1a"})
    assert cli.main(["--as", "t1a", "maintenance", "end", "3"]) == 0
    out = capsys.readouterr().out
    assert "#3" in out and "(ended by t1a)" in out
    with pytest.raises(SystemExit):
        cli.main(["--as", "t1a", "maintenance", "end"])


def test_timers_list_and_set(server, capsys):
    row = {"key": "assessment_sla", "label": "Assessment SLA", "stage": "assessing",
           "highway_seconds": 1200, "race_seconds": 600}
    server.reply("GET", "/api/timers/", body={"mode": "race", "timers": [row, {**row, "key": "x",
                                                                                "highway_seconds": 90}]})
    server.reply("POST", "/api/timers/assessment_sla/", body={**row, "highway_seconds": 7200})
    cli.main(["--as", "t1a", "timers"])
    cli.main(["--as", "t1a", "timer", "assessment_sla", "--highway", "2h", "--race", "600",
              "--reason", "ops"])
    assert server.calls[-1][3] == {"highway_seconds": 7200, "race_seconds": 600, "reason": "ops"}
    out = capsys.readouterr().out
    assert "mode: race" in out
    assert "assessing  assessment_sla       highway   20m  race   10m  Assessment SLA" in out
    assert "highway   90s" in out and "highway    2h" in out
    with pytest.raises(SystemExit, match="duration"):
        cli.main(["--as", "t1a", "timer", "x", "--highway", "soon", "--race", "1m", "--reason", "r"])


RCA = {"case": "CASE-0000-0042", "state": "review", "finalize_blocked_by": ["five_whys"], "markdown": "# RCA",
       "sections": [{"key": "summary", "state": "approved"}, {"key": "five_whys", "state": "changes_requested"}]}


def test_rca_verbs(server, capsys, tmp_path):
    base = "/api/cases/CASE-0000-0042/rca"
    server.reply("GET", f"{base}/", body=RCA)
    server.reply("POST", f"{base}/approve/", body={"approved": ["summary"], "rca": RCA,
                                                   "skipped": [{"section": "five_whys", "reason": "changes requested"}]})
    server.reply("POST", f"{base}/sections/five_whys/", body={"rca": RCA})
    server.reply("POST", f"{base}/sections/five_whys/request-changes/", body={"rca": RCA})
    server.reply("POST", f"{base}/legal-clearance/", body={"rca": RCA})
    cli.main(["--as", "t1a", "rca", "CASE-0000-0042"])
    cli.main(["--as", "t1a", "rca", "CASE-0000-0042", "approve"])
    assert server.calls[-1][3] == {"sections": "all"}
    cli.main(["--as", "t1a", "rca", "CASE-0000-0042", "edit", "five_whys", "1.", "2."])
    assert server.calls[-1][3] == {"body": "1. 2."}
    cli.main(["--as", "t1a", "rca", "CASE-0000-0042", "changes", "five_whys", "add", "times"])
    cli.main(["--as", "t1a", "rca", "CASE-0000-0042", "legal", "cleared", "by", "legal"])
    assert server.calls[-1][3] == {"note": "cleared by legal"}
    out = capsys.readouterr().out
    assert "# RCA" in out and "before final: five_whys" in out
    assert "approved: summary" in out and "skipped five_whys: changes requested" in out
    with pytest.raises(SystemExit, match="needs 2"):
        cli.main(["--as", "t1a", "rca", "CASE-0000-0042", "edit", "summary"])
    with pytest.raises(SystemExit, match="-o FILE"):
        cli.main(["--as", "t1a", "rca", "CASE-0000-0042", "export", "internal"])


def test_mode_show_switch_keep_and_dismiss(server, capsys):
    race = {"mode": "race", "race": {"started_at": "2026-11-28T20:31:00Z", "opened_by": "t2a",
                                     "reason": "release", "still_racing_due": True}, "suggestion": None}
    highway = {"mode": "highway", "race": None, "suggestion": {"id": "s-1", "reason": "3 internal faults"}}
    server.reply("GET", "/api/mode/", body=highway)
    server.reply("POST", "/api/mode/", body=race)
    server.reply("POST", "/api/mode/still-racing/", body=race)
    server.reply("POST", "/api/mode/suggestions/s-1/dismiss/", body={**highway, "suggestion": None})
    cli.main(["--as", "t1a", "mode"])
    cli.main(["--as", "t1a", "mode", "race", "--reason", "release"])
    assert server.calls[-1][3] == {"mode": "race", "reason": "release"}
    cli.main(["--as", "t1a", "mode", "keep"])
    cli.main(["--as", "t1a", "mode", "dismiss", "s-1", "--reason", "flaky"])
    out = capsys.readouterr().out
    assert "suggested race mode (s-1): 3 internal faults" in out
    assert "RACE MODE since 2026-11-28T20:31 by t2a: release" in out and "still racing?" in out
    with pytest.raises(SystemExit, match="--reason"):
        cli.main(["--as", "t1a", "mode", "highway"])
    with pytest.raises(SystemExit, match="suggestion id"):
        cli.main(["--as", "t1a", "mode", "dismiss"])


def test_digest_shows_the_latest_or_explains(server, capsys):
    server.reply("GET", "/api/digest/", body={"digest": None})
    cli.main(["--as", "t1a", "digest"])
    server.reply("GET", "/api/digest/", body={"digest": {"created_at": "2026-11-28T18:00:00Z", "recipient": "t2a",
                                                         "body": "2 open T2 incidents.", "cases": []}})
    cli.main(["--as", "t1a", "digest"])
    out = capsys.readouterr().out
    assert "No T2 digest yet" in out
    assert "T2 digest 2026-11-28T18:00 to t2a\n2 open T2 incidents." in out


def test_grade_shows_the_record_and_records_a_grade(server, capsys):
    record = {"case": "CASE-0000-0042", "fixed_at_tier": "T2", "resolve_reason": "failed over the DB",
              "exits": [{"id": 381, "from_tier": "T1", "to_tier": "T2", "by": "person", "seconds_in_tier": 540,
                         "timing": "on_time", "needs_judgment": True, "reason": "needs DB access", "grade": None},
                        {"id": 390, "from_tier": "T2", "to_tier": "T2", "by": "person", "seconds_in_tier": 60,
                         "timing": "on_time", "needs_judgment": False, "reason": "", "grade": {"grade": "warranted"}}],
              "triage_decisions": [{"id": "d1", "verdict": "real", "responsibility": "internal", "actor": "system:t1-assistant",
                                    "grade": None}]}
    server.reply("GET", "/api/cases/CASE-0000-0042/escalation-record/", body=record)
    server.reply("POST", "/api/cases/CASE-0000-0042/escalation-grades/", body=record)
    cli.main(["--as", "t1a", "grade", "CASE-0000-0042"])
    cli.main(["--as", "t1a", "grade", "CASE-0000-0042", "escalation", "381", "warranted", "needed DB failover", "--assisted-by", "claude"])
    assert server.calls[-1][3] == {"subject": "escalation", "subject_id": "381", "grade": "warranted",
                                   "justification": "needed DB failover", "assisted_by": "claude"}
    out = capsys.readouterr().out
    assert "#381 T1→T2 by person after 9m · on_time · needs judgment" in out
    assert "why: needs DB access" in out
    assert "graded warranted" in out
    assert "triage d1: real / internal by system:t1-assistant" in out
    with pytest.raises(SystemExit, match="needs SUBJECT"):
        cli.main(["--as", "t1a", "grade", "CASE-0000-0042", "escalation", "381"])


def test_hooks_list_events_add_remove(server, capsys):
    hook = {"id": "h1", "url": "https://example.test/watch", "events": ["case.promoted"],
            "filters": {"source": ["sumo"]}, "recent_deliveries": [
                {"at": "2026-11-28T18:00:00Z", "event": "case.promoted", "status": "delivered", "status_code": 200}]}
    server.reply("GET", "/api/hooks/", body={"hooks": [hook], "events": {"case.promoted": "An assessment became an incident."}})
    server.reply("POST", "/api/hooks/", body=hook)
    server.reply("DELETE", "/api/hooks/h1/", status=204, body=None)
    cli.main(["--as", "t1a", "hooks"])
    cli.main(["--as", "t1a", "hooks", "events"])
    cli.main(["--as", "t1a", "hooks", "add", "--url", "https://example.test/watch", "--secret", "s" * 16,
              "--event", "case.promoted", "--filter", "source=sumo", "--filter", "severity=P1,P2"])
    assert server.calls[-1][3]["filters"] == {"source": ["sumo"], "severity": ["P1", "P2"]}
    cli.main(["--as", "t1a", "hooks", "remove", "h1"])
    out = capsys.readouterr().out
    assert "h1  https://example.test/watch  case.promoted · source: sumo" in out
    assert "case.promoted delivered 200" in out
    assert "An assessment became an incident." in out
    assert "Removed h1." in out
    with pytest.raises(SystemExit, match="--url and --secret"):
        cli.main(["--as", "t1a", "hooks", "add"])
    with pytest.raises(SystemExit, match="hook id"):
        cli.main(["--as", "t1a", "hooks", "remove"])


def test_autonomy_text_shows_proposals_overrides_and_the_record():
    status = {"window_days": 30, "min_graded": 20, "bar": 0.95,
              "proposals": [{"kind": "widen", "verdict": "false_positive", "cell": "*", "mode": "race",
                             "to": ["auto_resolve"], "why": "20/20"}],
              "overrides": [{"id": "o-1", "verdict": "false_positive", "cell": "*", "mode": "highway",
                             "matrix_action": "auto_resolve"}],
              "cells": [{"verdict": "false_positive", "cell": "*", "mode": "race", "correct": 20, "graded": 20,
                         "costly_misses": 1, "effective_action": "no_action", "model": "m"}]}
    text = cli._autonomy_text(status)
    assert "PROPOSAL widen false_positive · * · race -> auto_resolve" in text
    assert "override o-1" in text and "20/20 correct · 1 costly" in text
    assert "no graded AI" in cli._autonomy_text({**status, "cells": []})


def test_feed_reads_with_the_feed_key_not_a_user_key(server, capsys, tmp_path):
    key_file = tmp_path / "feed.key"
    key_file.write_text("wf_1_abc\n")
    update = {"cursor": 3, "case": "CASE-0000-0042", "service": "checkout", "kind": "update",
              "subject": "Update: checkout", "body": "Errors are back to normal.", "sent_at": "2026-12-21T13:00:00Z"}
    server.reply("GET", "/api/feed/?after=0&limit=50", body={"feed": "acme", "updates": [update], "next": 3,
                                                             "has_more": False})
    server.reply("GET", "/api/feed/?after=3&limit=50", body={"feed": "acme", "updates": [], "next": 3,
                                                             "has_more": False})
    cli.main(["feed", "--key-file", str(key_file)])
    cli.main(["feed", "--key-file", str(key_file), "read", "--after", "3"])
    out = capsys.readouterr().out
    assert "[3] 2026-12-21T13:00 CASE-0000-0042 checkout (update)\n  Update: checkout" in out
    assert "next: --after 3" in out
    assert "No updates on feed:acme after cursor 3." in out
    assert server.calls[0][2]["Authorization"] == "Bearer wf_1_abc"


def test_feed_explains_a_missing_key_file(server, tmp_path):
    with pytest.raises(SystemExit, match="can't read the feed key file"):
        cli.main(["feed", "--key-file", str(tmp_path / "missing.key")])


def test_feed_shows_requests_and_writes_back_with_the_feed_key(server, capsys, tmp_path):
    key_file = tmp_path / "feed.key"
    key_file.write_text("wf_1_abc\n")
    update = {"cursor": 4, "case": "CASE-0000-0042", "service": "checkout", "kind": "initial",
              "subject": "Supplier degraded", "body": "Please check.", "sent_at": "2026-12-21T14:00:00Z",
              "request": {"verify": "impact", "request_id": "c0ffee"}}
    server.reply("GET", "/api/feed/?after=0&limit=50", body={"feed": "acme", "updates": [update], "next": 4,
                                                             "has_more": False})
    reply = {"id": 1, "case": "CASE-0000-0042", "kind": "answer", "verify": "impact", "verdict": "affected",
             "body": "4% errors", "at": "2026-12-21T14:01:00Z"}
    server.reply("POST", "/api/feed/answers/", status=201, body=reply)
    server.reply("POST", "/api/feed/messages/", status=201, body={**reply, "kind": "message", "verify": "",
                                                                  "verdict": ""})
    cli.main(["feed", "--key-file", str(key_file)])
    cli.main(["feed", "--key-file", str(key_file), "answer", "c0ffee", "affected", "4% errors"])
    cli.main(["feed", "--key-file", str(key_file), "message", "case-42", "is search affected too?"])
    out = capsys.readouterr().out
    assert "please verify impact" in out and "answer c0ffee" in out
    assert "Recorded on CASE-0000-0042: impact check: affected." in out
    assert "Recorded on CASE-0000-0042: message." in out
    posts = [c for c in server.calls if c[0] == "POST"]
    assert posts[0][3] == {"request_id": "c0ffee", "verdict": "affected", "details": "4% errors"}
    assert posts[1][3] == {"case": "CASE-0000-0042", "body": "is search affected too?"}
    assert all(c[2]["Authorization"] == "Bearer wf_1_abc" for c in posts)


def test_show_prints_customer_verification(server, capsys):
    case = {"number": "CASE-0000-0042", "stage": "incident", "title": "t", "current_tier": "T1",
            "customer_verification": [{"feed": "acme", "impact": {"verdict": "affected", "details": "", "at": "x"},
                                       "recovery": "asked, no answer yet"}]}
    server.reply("GET", "/api/cases/CASE-0000-0042/", body=case)
    server.reply("GET", "/api/cases/CASE-0000-0042/history/", body=[])
    cli.main(["--as", "t1a", "show", "CASE-0000-0042"])
    assert "feed:acme        impact affected; recovery asked, no answer yet" in capsys.readouterr().out


def test_link_check_and_env(server, capsys):
    server.reply("POST", "/api/cases/CASE-0000-0042/links/", body=[{"kind": "caused by", "direction": "out",
                                                                    "other": "CASE-0000-0040 — db"}])
    server.reply("POST", "/api/checks/session/", body={"check_id": "c", "status": "done", "verdict": "failing",
                                                       "case": "CASE-0000-0043"})
    server.reply("GET", "/api/environments/staging/status/latest", body={"environment": "staging"})
    server.reply("GET", "/api/environments/staging/digests?special=true", body=[])
    cli.main(["--as", "t1a", "link", "case-42", "case-40", "--kind", "caused_by"])
    cli.main(["--as", "t1a", "check", "--user", "cust-881"])
    cli.main(["--as", "t1a", "env", "status", "staging"])
    cli.main(["--as", "t1a", "env", "digests", "staging", "--special", "true"])
    out = capsys.readouterr().out
    assert "out caused by    CASE-0000-0040 — db" in out
    assert "done failing  opened CASE-0000-0043" in out
    assert '"environment": "staging"' in out and "No digests." in out
    posts = [c for c in server.calls if c[0] == "POST"]
    assert posts[0][3] == {"other": "CASE-0000-0040", "kind": "caused_by"}
    assert posts[1][3] == {"session_id": "", "user_id": "cust-881"}
    assert all(c[2]["Authorization"].startswith("Bearer ") and c[2]["Authorization"] != "Bearer " for c in posts)


def test_feed_shows_what_this_feed_already_answered(server, capsys, tmp_path):
    key_file = tmp_path / "feed.key"
    key_file.write_text("wf_1_abc\n")
    update = {"cursor": 5, "case": "CASE-0000-0042", "service": "checkout", "kind": "update", "subject": "s",
              "body": "b", "sent_at": "2026-12-21T16:00:00Z",
              "request": {"verify": "recovery", "request_id": "r1",
                          "answered": {"verdict": "still_affected", "at": "2026-12-21T16:05:00Z"}}}
    server.reply("GET", "/api/feed/?after=0&limit=50", body={"feed": "acme", "updates": [update], "next": 5,
                                                             "has_more": False})
    cli.main(["feed", "--key-file", str(key_file)])
    assert "✓ you answered the recovery check: still affected (2026-12-21T16:05)" in capsys.readouterr().out


def test_reviews_lists_drafts_waiting(server, capsys):
    server.reply("GET", "/api/communications/pending/", body=[
        {"id": "c1", "case": "CASE-0000-0042", "subject": "Re: checkout", "recipients": ["feed:acme"],
         "review_deadline": "2026-12-21T16:30:00Z", "ai_drafted": True}])
    cli.main(["--as", "t1a", "reviews"])
    assert "2026-12-21T16:30:00  CASE-0000-0042  AI c1  Re: checkout  -> feed:acme" in capsys.readouterr().out
