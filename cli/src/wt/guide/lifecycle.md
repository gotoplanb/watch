# The case lifecycle

ADR-069 (one case), ADR-007 (incident state), ADR-001 and ADR-010 (the escalation engine), ADR-009
(intake dedupe).

## One case, four stages

Everything that happens about one occurrence is one **case**, with one number for life (CASE-0000-0042)
and one history. Its **stage** decides which rules apply and who mostly works it:

| Stage | The question | Who mostly works it |
|---|---|---|
| **assessing** | Are customers affected? | Automation and AI, then T1/T2; deadline timers still apply |
| **incident** | Restore service | T2 owns it; T1 automated or human; T3 by escalation |
| **review** | What did we learn? (the RCA) | T2 drafts; only T3 finalizes |
| **closed** | | Read-only history |

A signal opens a case at assessing; promoting it makes it an incident on the same page and number.
A trusted direct intake (`wt intake`) opens a case straight at the incident stage.

**Review is chosen** (`wt review`): T2 or T3 marks a case, and escalation to T3 marks it
automatically (only T3 can clear that). On resolve, a marked case moves to review; otherwise it
closes. A closed case can still be sent to review later.

## Incident state

While a case is an incident it has:
- **current tier**: T1, T2 or T3.
- when it was **acknowledged** at that tier.

It can be resolved at any tier. The engine's audit rows call the states OPEN and RESOLVED.

## The clock

Each tier has a deadline: by default 15 minutes at T1, 30 at T2, 60 at T3 in highway mode, and
8 / 15 / 30 in race mode. They live in the timer catalog with every other deadline (`wt timers`,
the Timers page; an admin changes them with a reason, #77). A change applies at the next tier
entry: the running tier keeps its deadline. Extending one incident's deadline is deliberately not
supported (ADR-007). In the cloud, AWS Step Functions holds one wait per tier and reads its timeout
from the catalog at tier entry. Locally, `make dev` runs the same decisions without Step Functions.

Cases have deadlines before they're incidents too. The **assessment SLA** (20 minutes, 10 in race
mode) pages the T2 on call once if a case is still assessing when it runs out.

When a deadline passes, **acknowledged or not**, the incident escalates automatically, recorded as
`system:auto-escalation`, and the next tier's clock starts. At T3 there is nowhere further to go:
the incident stays open at T3, and in the cloud the missed deadline raises the `escalation-failed`
alarm (ADR-001, ADR-048). A missed T3 deadline is treated as a failure worth paging about.

## The three actions

| Action | What it does | Stops the clock? |
|---|---|---|
| **Acknowledge** | "I've got this." Records the time on the history; changes nothing else. | **No.** An acknowledged incident still escalates at its deadline. Acknowledging is not progress. |
| **Escalate** | Moves to the next tier, starts that tier's clock, pages its on-call. | Ends this tier's clock. |
| **Resolve** | Closes the incident. | Ends it. No timer is left running. |

Escalate and resolve are tier-ending decisions: each tier's wait is consumed exactly once. Two
people acting at once can't both succeed: an action states the tier it expects (`--expect T1`
in `wt`), and the server refuses with 409 if the incident has already moved.

## Who resolves

A person resolves incidents. A recovering monitor never does (ADR-059): the signal is
recorded on the incident and a responder decides. The one automatic exception today is the T1
triage assistant (ADR-036), which closes an incident it classifies as a false positive while in
highway mode, with its decision recorded for review.

**Modes** (ADR-035, ADR-053): "highway" is normal operation, healthy until an alert says
otherwise. "Race" is for releases and other high-risk windows, when healthy must be proven:
- Every deadline uses its shorter race value (`wt timers`).
- Triage's false positives need a person to confirm.
- A band across every page says who started it, when and why.

T2 or T3 switches it, both ways, with a reason (`wt mode race --reason …`, `wt mode highway
--reason …`). It never switches itself:
- After four hours T2 and T3 are asked "still racing?" (`wt mode keep`).
- When triage sees several real internal faults close together it **suggests** race mode. Starting
  race mode accepts the suggestion; `wt mode dismiss <id> --reason …` declines it. Both are recorded.

## Intake and duplicates

Duplicates are detected while an incident is open: the source's event id, or a hash of the
payload. A retry while it's open does nothing; the same event after it's resolved opens a new one
(ADR-009). Assessments dedupe differently: a source's delivery is remembered even after the
assessment closes, so a retried webhook never reopens a question already answered (ADR-054). Most signals now go through assessments first (see `wt guide assessments`). The direct
incident intake (`wt intake`) is for sources trusted enough to skip that step.
