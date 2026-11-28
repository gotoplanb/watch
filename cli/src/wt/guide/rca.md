# Root-cause analysis: the review stage

ADR-071 (review stage), ADR-069 (one case), ADR-055 (curated evidence).

A case goes to **review** when it's resolved after being marked for review (`wt review`; reaching
T3 marks it automatically). The RCA is ten **sections**, each with its own state:

    summary  impact  timeline  root_cause  five_whys  contributing_factors
    detection_gaps  escalation_audit  defect_classification  corrective_actions

    empty → ai_draft ("check it") → drafted → changes_requested → approved

**Who does what.** Anyone at T2 or T3 drafts, edits, comments, curates evidence and sends it to
T3; in practice the T2 does most of it. **Only T3** approves sections, requests changes and
finalizes. Finalize needs every section approved and the incident resolved, and it closes the case.
Editing an approved section sends it back for approval.

    wt --as t2a rca CASE-0000-0007 draft                      # AI drafts every empty section
    wt --as t2a rca CASE-0000-0007 apply                      # accept the drafts (or name sections)
    wt --as t2a rca CASE-0000-0007 edit root_cause "A migration ran after the deploy."
    wt --as t2a rca CASE-0000-0007 send                       # ready for T3
    wt --as t3a rca CASE-0000-0007 changes five_whys "Add the deploy time."
    wt --as t3a rca CASE-0000-0007 approve                    # every ready section; says what it skipped
    wt --as t3a rca CASE-0000-0007 finalize                   # refused with the sections still in the way
    wt --as t2a rca CASE-0000-0007                            # the RCA, section states, what blocks final

**Evidence.** Pick original events (a check result, a decision, a specialist's action) into the
curated timeline; each selection links back to its source:

    wt --as t1a show CASE-0000-0007                           # events carry ids, e.g. #342
    wt --as t2a do CASE-0000-0007 curate event=342 section=root_cause note="..."

**Exports.** The internal PDF has everything. The partner PDF keeps to plain language (summary,
impact, timeline, root cause, corrective actions: no names, internal links, escalation audit or
five whys) and needs the RCA final and legal clearance recorded. Every export is in the history.

    wt --as t3a rca CASE-0000-0007 legal "cleared by legal (J. Ortiz) by email"
    wt --as t2a rca CASE-0000-0007 export external -o rca.pdf

**Corrective actions** have an owner, a due date and a state, and need verification to complete:

    wt --as t2a do CASE-0000-0007 remediation title="Canary config" owner=t2a due_date=2026-12-01
    wt --as t2a remediation <id> state=done verification="canary live"
