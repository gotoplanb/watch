# Assessing: signals before incidents

ADR-054 (assess first), ADR-055 (the workspace), ADR-059 (correlation), ADR-069 (one case).

## Why

A concern isn't an incident until customer impact is established. Treating every alert as an
incident makes the response metrics meaningless and pages people for noise. So a signal opens a
case at the **assessing** stage (CASE-0000-0007), and the incident clock only starts if it is
**promoted**: the same case, number and history move on to the incident stage.

## How an assessment is worked

Open, record evidence, conclude, then dispose:

    wt --as t1a new "checkout errors" --signal "5xx up" --customer "Example Gateway"
    wt --as t1a do CASE-0000-0007 evidence summary="5xx at 4%" result="4% for 10m"
    wt --as t1a do CASE-0000-0007 conclusion verdict=degraded confidence=high reason="sustained"
    wt --as t1a do CASE-0000-0007 promote reason="customer impact"

The ways it can end:

| Outcome | When |
|---|---|
| **Closed · no issue** | A "no issue" conclusion. The evidence stays on record. |
| **Monitoring** | Inconclusive, or a supplier is still unstable. Stays open; a policy reruns its checks every 30 minutes by default (ADR-061). |
| **Promoted** | Impact confirmed. An incident opens at T1 (or T2 by policy), with the history attached. |

The server enforces the order. Promotion needs evidence of degradation (or an explicit
immediate-incident policy reason). Closing as "no issue" needs a "no issue" conclusion.

## The answer, and where it routes

Whichever way it ends, an assessment is there to produce an answer (ADR-085): whose problem
(`internal`, `vendor` or `client`), how many it touches (`none`, `low`, `moderate`, `high`; the scale
is in `wt report`) and what kind (`software` or `environment`). The first complete answer is timed,
and graded part by part afterwards.

    wt --as t1a do CASE-0000-0007 answer responsibility=internal impact=low fault_domain=software reason="our retry loop"

The answer drafts its routes (ADR-086): a message to the supplier or client, a bug, or a page for the
on-call engineer. Each is a draft with a timer; `wt show` lists them under `routes`. Send one now,
edit it or cancel it, or let its timer do it:

    wt --as t1a do CASE-0000-0007 route route=<id> decision=send expected_version=1

While the case is open, Watch lifts telemetry quiet mode for the case's services that have a
quiet-mode flag (ADR-088), so their debug logs flow, and restores it when the case closes or after a
time limit. `wt show` lists the lifts under `quiet:`. Lift another service, or restore one early:

    wt --as t1a do CASE-0000-0007 telemetry service=acme decision=lift reason="need the debug logs"

## Automation (policies)

A **policy** matches assessments by customer, service and supplier, and runs **diagnostic checks**:
saved queries against our own telemetry (Prometheus, Sumo Logic), or a one-off HTTP check of an
endpoint such as a supplier's API (ADR-063). From their results it can
conclude, then promote on breach, close on "no issue", or draft a customer communication. A
responder who steps in during automation takes over the decision.

## The workspace

Everything about an assessment lives in one history: notes, photos, checks, conclusions,
messages, specialist handoffs, and later the RCA. Every workspace action is available in `wt do`;
see `wt do --help`.
