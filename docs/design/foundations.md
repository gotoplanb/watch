# Watch design foundations: users, the case, and its stages

Draft for watch#75 (the UI redesign) and the case-model issue. It's written to be argued with:
anything marked *(assumption)* needs Dave's confirmation. The operating model behind it is the
"Highway Mode, Race Mode" auto-shop post on davestanton.com.

## 1. Who Watch is for

### The primary persona: the Tier 2 SRE

Design for this person first. When something is unclear, choose what makes their work faster and safer.

- **Who:** a site reliability engineer on the T2 rota. They know the services and the dependencies, and they have authority to act in production.
- **Why T2 and not T1:** Watch automates as much of Tier 1 as it can, on timers so required steps (an email, a route to T2) happen even while automation is still working. Policies run diagnostics, close no-issue signals, promote confirmed impact, and draft communications; the AI T1 assistant classifies. What automation can't settle lands on T2. So T2 is where the human work concentrates.
- **Where and on what:** paged by Grafana IRM, often away from a desk, frequently at night. The first seconds happen on a **folded iPhone Duo** (outer screen). The working minutes happen **unfolded**, or on a laptop if one is close.
- **What they need, in order:**
  1. *Is this mine, and how much time do I have?* The case, why they were paged, and the tier clock.
  2. *What do we already know?* The handoff brief, the evidence so far, what automation tried.
  3. *Act:* acknowledge, gather evidence, engage a specialist, communicate, escalate or resolve.
  4. *Hand it on cleanly:* a history good enough that T3, or the RCA, doesn't have to ask.
- **What they don't want:** configuration in their way, three pages for one occurrence, or anything that reads differently on the phone than it did on the laptop.

### Everyone else, by how much the design should bend for them

| Who | What they do in Watch | Design weight |
|---|---|---|
| **T1 (human)** *(assumption: a thin, mostly automated layer)* | Acknowledges and does first checks when automation hands off; often the AI T1 assistant does this job | Secondary: the outer-screen "paged" view serves them too |
| **T3** *(assumption: senior engineers or incident leads)* | Takes escalations; approves RCAs; switches race mode (T2+) | Secondary: same case page, more authority |
| **Specialist (SME)** | Paged for knowledge, not authority; answers in the case without owning it (ADR-052) | Tertiary: a focused "you were asked about…" view |
| **Admin / platform owner** | Policies, dependencies, routing, heartbeats, webhooks, users | Tertiary: desktop-first is fine; keep it out of the responder's way |
| **Stakeholders and customers** | Receive communications; read the public status page | No login. They see what Watch *sends*, so the writing matters more than the UI |
| **Automation and AI** (T1 assistant, policies, handoff briefs, RCA drafter) | Write to the case history as named actors | Not users, but their output must be legible and gradeable on the page |

Roles stay as today: tiers are Django groups, and acting needs the case's current tier or higher (ADR-008).

## 2. One occurrence = one case

An assessment, an incident and an RCA aren't three things that point at each other. They're
**stages of one case**, and different rules apply and different people do most of the work at each stage.

```mermaid
stateDiagram-v2
  direction LR
  [*] --> Assessing: a signal arrives (or an operator opens one)
  Assessing --> Closed: no customer impact
  Assessing --> Assessing: monitoring / rechecks
  Assessing --> Incident: impact confirmed (promote)
  [*] --> Incident: direct intake (e.g. T0 bridge)
  Incident --> Review: resolved
  Review --> Closed: RCA final and actions tracked
  Incident --> Closed: resolved, not marked for review
  Closed --> Review: sent to review later (T2+)
```

| Stage | The question | Rules in force | Who mostly works it | Clock |
|---|---|---|---|---|
| **Assessing** | Are customers affected? | Policies, diagnostics, correlation, rechecks, maintenance windows (ADR-054–064) | Automation (scripts and AI enriching the assessment) does most of it; T1 looks and adds evidence; T2 when routed | **Yes, deadline timers** drive what must happen even while automation works: the communication SLA and review window (auto-send), monitoring rechecks, specialist acknowledgement deadlines. The incident tier clock doesn't start until promotion. *Built since this draft: the assessment SLA routes an unresolved assessment to T2 (ADR-070)* |
| **Incident** | Restore service | Tier lifecycle, escalation engine, paging, communications SLAs, race mode (ADR-007, 012, 013, 053, 055, 066) | T2 owns it; T1 automated or human; T3 by escalation; specialists consulted | The tier SLA clock, from promotion |
| **Review** | What did we learn? | RCA document, curated events, corrective actions with owners and due dates | T2 owner drafts with AI; **only T3 finalizes** | Corrective-action due dates |
| **Closed** | — | Read-only history; can reopen as a new case | — | — |

**Review is chosen** (ADR-069): T2 or T3 marks a case for review, and escalation to T3 marks it automatically (only T3 clears that). A **Problem** is different: it spans many cases (recurring causes), so it stays its own record and links to cases.

**What this means for the UI:** there is one **case page**. Its stage decides what's prominent, but the URL, the history and the header never change. The
"promote" action changes the stage on the same page instead of sending you to a new one.

| Stage | Hero of the page | Primary actions |
|---|---|---|
| Assessing | Signal, evidence, diagnostics results | Run check, add evidence, conclude: close, monitor, **promote** |
| Incident | Tier, clock, owner, handoff brief | **Acknowledge, escalate, resolve**; communicate; engage a specialist |
| Review | The RCA document and curated timeline | Edit, curate, add corrective actions, finalize |

## 3. The case page on the iPhone Duo

The same page, three postures (measured Safari viewports: outer 382×580, inner portrait 669×867, inner landscape 867×585).

- **Outer (folded): "you were paged."** The header shows the case number, title, stage badge, tier and the clock counting down. Next comes the "why you" line (handoff brief summary). Then the stage's primary actions sit in a bottom bar in thumb reach, above Safari's own bar. History comes below, newest first. No sidebar and no composer until you ask.
- **Inner (unfolded): "work the case."** Two panes. Left: the history (conversation and evidence) with the composer. Right: the stage panel (decision rail while assessing, tier/clock/actions plus communications while it's an incident, the RCA document while in review). Both inner orientations use the two-pane layout; landscape just gives each pane more room.
- **Desktop:** the inner layout with room for the navigation rail.

Unfolding mid-task keeps the URL, scroll position and any unsent draft: it's one page reflowing, not a different page.

## 4. Navigation, from the T2's point of view

*(proposal)*

- **Primary:** *My cases*, meaning what's assigned to me or paged to my tier, ordered by clock. Then *All cases*, with stage filters (assessing, incident, review). Then *On call*.
- **Secondary:** Reports, Problems, Environments, the session check tool.
- **Admin, separate:** Automation and routing, dependencies, subject areas, heartbeats, webhooks, users and settings.
- **Global state, always visible:** race mode (the band from ADR-053) and your own on-call status.

## 5. Much of the work happens through an assistant

A T2 working a case is often **talking to Claude or Codex**, which acts on Watch through MCP: adding notes, running checks, drafting and approving RCA sections, escalating. So:

- **Principle (ADR-068): 100% of a case's life cycle can be done solely over MCP, with the human and the AI collaborating.** Everything on the case page works over MCP (and `wt`), built API → `wt` → MCP → browser. (Built since this draft: ADR-068, the whole case life cycle over MCP.) Earlier, MCP only covered incident actions, so the case model (#76) needs case-wide tools.
- **The page reflects changes made elsewhere** without a reload. An action over MCP appears in the history as the person *via* their assistant ("Maya via Claude").
- **Bulk where a conversation would be:** "apply and approve every section that's ready" is one call, and it reports what it skipped and why (#79).
- The UI is for seeing the whole case at once and for the paged moment on the phone. It isn't the only way in.

## 6. One vocabulary everywhere

UI, `wt`, the MCP tools, IRM page titles, emails and briefs should all use the same words:
**case**, with stage *assessing / incident / review / closed*; **signal** (what arrives); **tier**; **page**; **handoff brief**;
**communication**; **specialist**; **RCA**; **corrective action**; **problem**; **race mode / highway mode**.

Decided (ADR-069): **one number per case** (`CASE-0000-0142` everywhere), not stage prefixes. One number makes the
"same occurrence" idea real.
