"""ADR-068: a case's whole life cycle can be done over MCP alone, the human and the AI together.

Two halves: a contract that every case action has an MCP tool (adding an action without its tool
fails here), and one case driven from a hand-opened signal to a final RCA using only MCP tools."""
import asyncio
import base64
from datetime import date, timedelta

import pytest
from django.contrib.auth.models import Group, User

from incidents import mcp_server
from incidents.assessment_api import CaseViewSet
from incidents.models import DiagnosticRule, SubjectArea
from incidents.operations_api import COMMUNICATION_ACTIONS
from incidents.operations_ui import WORKSPACE_ACTIONS

pytestmark = pytest.mark.django_db


def _registered():
    return {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}


def test_every_case_action_has_an_mcp_tool():
    tools = _registered()
    covered = mcp_server.LIFECYCLE_TOOLS
    assert set(WORKSPACE_ACTIONS) <= set(covered["workspace"]), "a workspace action has no MCP tool"
    assert set(COMMUNICATION_ACTIONS) <= set(covered["communication"]), "a communication action has no MCP tool"
    viewset_actions = {a.__name__ for a in CaseViewSet.get_extra_actions()} | {"list", "retrieve", "create"}
    assert viewset_actions <= set(covered["case"]), "a /api/cases/ action has no MCP tool"
    named = {tool for group in covered.values() for tool in group.values()} - {"the workspace tools above"}
    assert named <= tools, f"mapped to tools that aren't registered: {named - tools}"


@pytest.fixture
def people():
    def make(name, tier):
        user = User.objects.create_user(name)
        user.groups.add(Group.objects.get_or_create(name=tier)[0])
        return user
    return {"t1": make("t1a", "T1"), "t2": make("t2a", "T2"), "t3": make("t3a", "T3"),
            "sme": User.objects.create_user("dba")}


def _as(user):
    mcp_server._principal.set(user.pk)


def _ok(result):
    assert "error" not in result, result
    return result


def test_a_case_from_signal_to_final_rca_over_mcp_only(people, settings, django_capture_on_commit_callbacks):
    settings.ESCALATION_LOCAL_MODE = True
    DiagnosticRule.objects.create(name="Checkout errors", provider="fixture", query="q", minimum_samples=1,
                                  comparator="above", threshold=2, fixture_result={"value": 6, "samples": 100})
    area = SubjectArea.objects.create(name="Database")
    area.members.add(people["sme"])

    # Assessing: T1 opens it, gathers evidence, concludes.
    _as(people["t1"])
    opened = _ok(mcp_server.open_case("Checkout errors for Meridian", "Monitor: 5xx up", customer="Meridian",
                                      service="Checkout"))
    number = opened["case"]["number"]
    assert opened["case"]["stage"] == "assessing"
    assert opened["next"] == ["add_evidence or run_check", "conclude"]
    assert "error" in mcp_server.conclude(number, "degraded", "high", "too early")  # evidence first
    _ok(mcp_server.add_evidence(number, "5xx at 4%", "4% for 10 minutes", query="sum(5xx)/sum(all)"))
    assert [c["name"] for c in mcp_server.list_saved_checks()] == ["Checkout errors"]
    assert "error" in mcp_server.run_check(number, "No such check")
    pic = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode()
    _ok(mcp_server.attach_evidence(number, "graph.png", pic, description="error graph"))
    assert "error" in mcp_server.attach_evidence(number, "x.png", "not base64!")
    _ok(mcp_server.set_severity(number, "P2", "moderate", "one customer's checkout"))
    _ok(mcp_server.take_ownership(number, "I'll drive this"))
    _ok(mcp_server.conclude(number, "degraded", "high", "sustained 5xx on the loyalty path"))

    # Incident: promote, acknowledge, communicate, bring in a specialist.
    with django_capture_on_commit_callbacks(execute=True):
        promoted = _ok(mcp_server.promote(number, "customer impact confirmed"))
    assert (promoted["case"]["stage"], promoted["case"]["tier"]) == ("incident", "T1")
    _ok(mcp_server.acknowledge(number, "on it"))
    draft = _ok(mcp_server.draft_communication(number, "ops@meridian.example"))
    comm = mcp_server.list_communications(number)[0]
    assert draft["case"]["stage"] == "incident"
    _ok(mcp_server.edit_communication(comm["id"], "Update: checkout errors", "We're on it.", "ops@meridian.example"))
    _ok(mcp_server.send_communication(comm["id"]))
    assert mcp_server.list_communications(number)[0]["state"] == "sent"
    assert "error" in mcp_server.send_communication("00000000-0000-0000-0000-000000000000")
    with django_capture_on_commit_callbacks(execute=True):
        _ok(mcp_server.escalate(number, "needs T2"))
    _as(people["t2"])
    assert [a["name"] for a in mcp_server.list_subject_areas()] == ["Database"]
    assert "error" in mcp_server.engage_specialist(number, "cache", area="Nope")
    engaged = _ok(mcp_server.engage_specialist(number, "does the pricing cache need a flush?", area="Database"))
    engagement = mcp_server.get_case(number)["engagements"][0]["id"]
    assert engaged["case"]["tier"] == "T2"  # a specialist never changes the tier
    _as(people["sme"])
    _ok(mcp_server.respond_to_engagement(engagement, "ack"))
    _ok(mcp_server.respond_to_engagement(engagement, "complete", "flushed the loyalty pricing cache"))
    _as(people["t2"])
    _ok(mcp_server.record_action(number, "mitigation", "rolled back release 2026.48"))
    _ok(mcp_server.mark_for_review(number, reason="customer-visible"))
    with django_capture_on_commit_callbacks(execute=True):
        resolved = _ok(mcp_server.resolve(number, "rollback verified"))
    assert resolved["stage"] == "review"

    # Review: T2 drafts, T3 finalizes.
    evidence = next(e for e in mcp_server.get_case(number)["history"] if e["kind"] == "evidence_added")
    event_id = next(e.pk for e in mcp_server._get(number).history.filter(kind="evidence_added"))
    assert evidence["body"] == "5xx at 4%"
    _ok(mcp_server.update_rca(number, summary="Release 2026.48 broke loyalty pricing for 37 minutes."))
    _ok(mcp_server.update_rca(number, root_cause="A migration ran after the deploy, not before."))
    _ok(mcp_server.curate_rca(number, event_id, "root_cause", note="the first hard signal"))
    owner_due = (date.today() + timedelta(days=7)).isoformat()
    _ok(mcp_server.add_corrective_action(number, "Run migrations before deploy", "t2a", owner_due))
    task = mcp_server.get_rca(number)["corrective_actions"][0]["id"]
    assert "error" in mcp_server.update_corrective_action(task, "done")  # done needs verification
    _ok(mcp_server.update_corrective_action(task, "done", "pipeline step added and tested"))
    drafted = _ok(mcp_server.draft_rca(number))
    assert "summary" not in drafted["drafted"]  # sections a person already wrote aren't redrafted
    assert set(drafted["drafted"]) >= {"impact", "five_whys", "escalation_audit"}
    applied = _ok(mcp_server.apply_rca_drafts(number))
    assert {s["section"]: s["reason"] for s in applied["skipped"]}["summary"] == "no AI draft waiting"
    _ok(mcp_server.edit_rca_section(number, "defect_classification", "Process: the pipeline ordered steps wrongly."))
    _ok(mcp_server.comment_rca_section(number, "five_whys", "Check the third why against the deploy log."))
    _ok(mcp_server.send_rca_to_t3(number))
    assert "Only T3" in mcp_server.approve_rca_sections(number)["error"]
    assert "Only T3" in mcp_server.finalize_rca(number)["error"]

    _as(people["t3"])
    _ok(mcp_server.request_rca_changes(number, "five_whys", "The third why needs the deploy timestamp."))
    approved = _ok(mcp_server.approve_rca_sections(number))  # "approve everything that's ready"
    assert {s["section"]: s["reason"] for s in approved["skipped"]} == {
        "five_whys": "changes requested; edit it first"}
    blocked = mcp_server.finalize_rca(number)
    assert blocked["blocking"] == ["five_whys"]
    assert "error" in mcp_server.export_rca(number, "external")  # needs final + legal clearance
    _as(people["t2"])
    _ok(mcp_server.edit_rca_section(number, "five_whys", "1. Pricing failed. 2. Cache key unset. 3. Migration ran at 20:16, after deploy."))
    _as(people["t3"])
    _ok(mcp_server.approve_rca_sections(number, ["five_whys"]))
    final = _ok(mcp_server.finalize_rca(number))
    assert (final["rca"]["state"], final["rca"]["finalized_by"]) == ("final", "t3a")
    assert mcp_server.get_case(number)["stage"] == "closed"
    assert "is final" in mcp_server.edit_rca_section(number, "summary", "x")["error"]
    rca = mcp_server.get_rca(number)
    summary = next(s for s in rca["sections"] if s["key"] == "summary")
    assert (summary["state"], summary["body"]) == ("approved", "Release 2026.48 broke loyalty pricing for 37 minutes.")
    assert rca["selections"] == [{"event": event_id, "section": "root_cause", "note": "the first hard signal"}]
    internal = _ok(mcp_server.export_rca(number))
    assert base64.b64decode(internal["pdf_base64"]).startswith(b"%PDF")
    _ok(mcp_server.record_legal_clearance(number, "cleared by legal (J. Ortiz) by email"))
    external = _ok(mcp_server.export_rca(number, "external"))
    assert external["filename"].endswith("-rca-external.pdf")
    case = mcp_server._get(number)
    assert case.history.filter(kind="rca_exported").count() == 2


def test_assessing_dispositions_and_errors_over_mcp(people):
    _as(people["t1"])
    number = mcp_server.open_case("Volume dip", "Customer asks about volume")["case"]["number"]
    _ok(mcp_server.monitor(number, "too early to tell"))
    assert mcp_server.get_case(number)["next"][0].startswith("recheck evidence")
    _ok(mcp_server.add_evidence(number, "volume normal", "within 4% of baseline"))
    _ok(mcp_server.conclude(number, "no_issue", "high", "volume within the normal band"))
    closed = _ok(mcp_server.close_no_issue(number, "no customer impact"))
    assert (closed["case"]["stage"], closed["case"]["outcome"], closed["next"]) == ("closed", "no_issue", [])
    assert mcp_server.promote("CASE-0000-9999", "x") == {"error": "no case 'CASE-0000-9999'"}
    assert "fields" in mcp_server.conclude(number, "sideways", "high", "x") or \
        "error" in mcp_server.conclude(number, "sideways", "high", "x")
    assert mcp_server.retry(number, "everything", "x") == {"error": "what must be automation or engine"}
    assert "error" in mcp_server.retry(number, "automation", "nothing failed")
    other = mcp_server.open_case("Related dip", "same customer")["case"]["number"]
    assert _ok(mcp_server.link_cases(number, other, "relates_to"))["linked"] is True
    assert mcp_server.link_cases(number, number) == {"error": "a record can't be linked to itself"}
    assert "error" in mcp_server.link_cases(number, "PRB-0000-9999")
    assert mcp_server.respond_to_engagement("00000000-0000-0000-0000-000000000000", "ack") == {
        "error": "no engagement '00000000-0000-0000-0000-000000000000'"}
    assert "error" in mcp_server.update_corrective_action("00000000-0000-0000-0000-000000000000", "done")
    assert mcp_server.list_communications("CASE-0000-9999") == {"error": "no case 'CASE-0000-9999'"}
    assert mcp_server.get_rca("CASE-0000-9999") == {"error": "no case 'CASE-0000-9999'"}
    assert mcp_server.update_rca("CASE-0000-9999") == {"error": "no case 'CASE-0000-9999'"}


def test_open_case_needs_a_responder_and_valid_fields(people):
    _as(User.objects.create_user("visitor"))
    assert mcp_server.open_case("x", "y") == {"error": "a responder role is required to open cases"}
    _as(people["t1"])
    assert mcp_server.open_case("", "y")["error"] == "check the fields"
