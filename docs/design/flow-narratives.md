# Flow narratives: one night in highway mode, one release in race mode

Draft for watch#75. The story comes first and the mockups follow it. Each beat names the **screen and
posture** it needs, so the beats become the shot list for the design session. Vocabulary follows
`foundations.md` §5 (case, stage, signal, tier, page, handoff brief, communication, specialist).
Anything marked *(open)* depends on a decision that hasn't been made yet (#76, #77, #78).

The protagonist both times is **Maya, the T2 SRE on watch**. The customers and suppliers are made up.

**Ground rule: Watch stands alone.** The only thing Watch needs in order to run is Watch. Most of a
case's history is people typing notes. Other tools add to Watch when they're present, but none of them
is required:

| If you also have… | You get… | Without it |
|---|---|---|
| Grafana IRM | Push, SMS or phone pages | Watch's own notification seam (ADR-013) |
| Grafana Cloud / Sumo Logic | Signals arriving by webhook; **links out** to traces and logs via correlation IDs | Operators open cases by hand and paste links |

Watch is a single pane of glass that **links out**. It doesn't build a web of integrations. The
design should look complete with every optional tool absent, and correlation links should look
like a bonus, not a hole when they're missing.

---

## Narrative 1 — Highway mode: a Tuesday night, healthy until proven otherwise

**21:10. Nothing reaches Maya, which is the point.** In the last hour Watch received 14 signals.
Policies ran diagnostics on each one. Eleven closed as *no issue* (a Sumo latency blip under the
session floor, and an Uptime Robot flap that cleared on recheck). Two are *monitoring* with
timed rechecks. Maya sees none of it except as a count. She's on the couch writing a runbook,
with notifications on.
> *Screen: none. This shows up later as a line in the hourly digest and as "auto-closed" in the
> inbox counts. The design should make automation's quiet work visible without demanding attention.*

**21:42. The assessment SLA pages her.** `CASE-0000-0142 · Hotel confirmations failing — Northwind
Rewards · via Square` has been *assessing* for 20 minutes, the default assessment SLA in highway mode (10 in race; an admin can edit both).
Automation couldn't settle it. Booking-confirmation errors rose for one customer and one supplier,
but the unique-session count sits right at the runbook's gate. Grafana IRM pushes to her phone,
which is folded.
> *Screen: case page, **outer**, stage = Assessing. Header: number, title, stage badge, clock.
> The "why you" line comes from the brief: "Unresolved after 20 min. Supplier 5xx up 4×, sessions
> at the threshold, no internal deploys since 14:00." Bottom bar: **Take ownership · Run check ·
> Open**.*

**21:43. She takes it and unfolds.** One tap on *Take ownership* is recorded in the history. She
opens the phone. It's the same URL and the same scroll position, now in two panes.
> *Screen: case page, **inner**, Assessing. Left pane: history (signal, diagnostics runs, the
> AI T1 classification "REAL · EXTERNAL, confidence medium") with the composer. Right pane:
> decision rail (current conclusion, impact, confidence, Close / Monitor / Promote).*

**21:47. She works the evidence.** She runs the session-span check against three affected session
IDs. All three fail on the supplier's confirm endpoint, and our side returns clean. She adds a
hypothesis to the history: "Square-side, scoped to confirm; no customer-visible failure yet
because retries succeed on the second attempt."
> *Screen: inner, composer in use (run check → result card inline in the history).*

**21:50. A communication drafts itself, and she edits it.** The policy for this supplier drafts a
heads-up email to Square's partner support. It has a 5-minute review window and goes out on its
own if she does nothing. She tightens one sentence and sends it now.
> *Screen: communication review, opened from the history card. It works inline on inner and as a
> sheet on outer. The countdown is the visual hero, and send/edit/suppress are equal-weight
> buttons.*

**21:52. Her conclusion is "monitor", not "promote."** No confirmed customer impact, an external
cause, and the supplier has been told. She records the conclusion *Monitoring: external,
retries masking* and leaves the 30-minute recheck on. She folds the phone and goes back to
the runbook.

**22:22. The recheck closes it.** Errors are back to baseline. The case closes with outcome
*no issue · external cause*. There's no RCA, because it never became an incident.
> *Screen: outer, a quiet notification. Case page shows the Closed stage, read-only.*

**22:35. Sidebar beat: the AI suggests race mode, and she says no.** Three unrelated signals
classified REAL · INTERNAL inside ten minutes cross the routing threshold. Watch posts **"Suggest
race mode"** with the evidence. Maya sees that all three are the same nonprod pipeline leaking
into prod alerts, dismisses it with a reason, and opens a ticket. The dismissal is recorded so the
suggester can be graded.
> *Screen: the suggestion prompt (#78). It's a card or banner that T2+ can accept or dismiss
> with a reason. It must be obvious that it's a suggestion and not a mode change.*

**What highway mode should feel like on screen:** calm. The defaults are quiet. Most of the
value is in things Maya *didn't* have to do, and the one case that reached her arrived with its
homework already done.

---

## Narrative 2 — Race mode: Wednesday release, healthy must be proven

**19:50. Maya flips Watch into race mode before the deploy.** It works like an iPhone Focus:
one control switches the posture for everyone. It has no checklist, no form and no gate, just a
required reason: "Release 2026.48: booking service + loyalty pricing change." The whole surface
changes. A band across the top of every page reads "RACE MODE · opened by Maya · 19:50 ·
Release 2026.48". It isn't color alone, because it has an icon, text and a pattern. T1 sees it too.
Timers switch to their race values at each one's next boundary. The pre-release checklist and the
rollback thresholds live outside Watch, in the team's process and in the monitoring platform
(Sumo Logic).
> *Screen: the mode toggle (#78). It's a Focus-style switch (Highway ⇄ Race) in the global chrome,
> with one reason field. The band on **inner** (full) and **outer** (compact but unmistakable).*

**20:15. Deploy starts. Maya actively watches.** She isn't waiting for a check-engine light. She
has the inbox open on the inner screen, filtered to the release's services. The T2 hourly digest
is suppressed, because nobody reads a digest during a release.
> *Screen: inbox, **inner**, list + detail. Race-mode state is visible in the list itself
> (tighter clocks, "needs human confirm" on candidates for auto-close).*

**20:31. A signal, and automation can't wave it off.** `CASE-0000-0151 · Checkout pricing errors —
Meridian Travel` arrives from a Sumo SLO monitor. In highway mode, triage could have auto-closed a
borderline false positive. In race mode a human has to confirm it. Diagnostics show 5xx
responses from the new loyalty-pricing path, and only since the deploy. Impact is confirmed, and
the policy **promotes** it. The case page stays where it is. The stage badge flips from Assessing
to **Incident**, and the tier clock starts at T1.
> *Screen: case page, inner, the moment of promotion. Same page, new hero: tier, clock, owner.*

**20:34. T1 hands off fast.** The T1 assistant acknowledges and runs the runbook's first steps.
Within a minute the release-correlation step shows customer impact, and the assistant escalates
to T2 straight away. A tier clock is the *longest* T1 may hold a case, not a wait it has to sit
through. Watch writes the **handoff brief** to the history and pages Maya through IRM.
Her phone is folded in her hand.
> *Screen: the hero shot. Case page, **outer**, Incident · T2, race band compact on top.
> Header: CASE-0000-0151, title, **T2 · 11:40 left** (race T2 SLA, open in #77). "Why you":
> "Pricing 5xx on loyalty path since the 20:15 deploy; 3.1% of Meridian checkouts; started
> with release 2026.48." Bottom bar in thumb reach, above Safari's bar:
> **Acknowledge · Escalate**.*

**20:35. Ack, unfold, start the rollback.** She acknowledges. That records who has it, and the
clock keeps running. She unfolds. On the left are the brief and the diagnostics. The signal
carries a correlation ID, so a **"View in Sumo"** link opens the matching logs and traces. On the
right are the tier, the clock and the actions, plus communications. She decides the release has
to come back out. She starts the rollback in the deploy tooling, outside Watch, and types a note
in the case: *"Initiating rollback of 2026.48. Loyalty pricing 5xx confirmed, see Sumo link."*
That note is the record. Nothing in Watch runs or watches the rollback.
> *Screen: case page, **inner**, Incident. The decision rail becomes the incident panel. The
> composer is the main input. Link-outs (correlation IDs → Sumo / Grafana) sit on the
> signal and evidence cards as small secondary links, so the card still looks complete
> without them.*

**20:37. The status update drafts itself on a 2-minute countdown.** The stakeholder update to
Meridian's account team is drafted with a 2-minute countdown (5 in highway mode). She fixes the
next-update time and sends it. In race mode any message gets a 5-minute answer, and Watch helps
her keep that promise.
> *Screen: communication card inline in the history, with the countdown prominent.*

**20:41. Specialist, deliberately.** The rollback is underway, but she wants to know whether the
pricing cache needs flushing. She engages the **database specialist** from the case. The tier
and the clock stay the same. The specialist sees a focused "you were asked about…" view and
answers in the history.
> *Screen: engage-specialist sheet, and the specialist's own narrow view (tertiary).*

**20:52. Resolve → Review.** She notes *"Rollback complete, cache flushed, errors at baseline"* and resolves.
She resolves. The case moves to **Review** on the same page. The RCA draft has the timeline
pre-curated, the five whys stubbed, and an escalation-correctness section waiting for her. Her
SLO is to have it in T3's hands within one business day, and only T3 can finalize it.
> *Screen: case page, inner, Review stage: the RCA document is the hero.*

**23:50. "Still racing?"** The window has been open four hours. The band asks whoever can close
it. The release has been healthy since 20:52, so Maya declares the all-clear with a reason. The
band disappears everywhere, and timers return to highway values at their next boundary. The mode
never closes itself.
> *Screen: the band's "still racing?" state, and the close control with a reason.*

**What race mode should feel like on screen:** awake. It's the same layout with a different
posture. Clocks are tighter and more visible, automation asks before it dismisses anything, and
nobody can miss what mode they're in.

---

## Shot list this produces (priority order for the mockups)

| # | Beat | Screen | Posture | Mode |
|---|---|---|---|---|
| 1 | Paged at T2 with handoff brief | Case page, Incident | **Outer** (hero) | Race, then Highway |
| 2 | Working the case, two panes | Case page, Assessing and Incident | **Inner** (hero) | Both |
| 3 | Promotion on the same page | Case page, Assessing → Incident | Inner | Race |
| 4 | Paged by assessment SLA | Case page, Assessing | Outer | Highway |
| 5 | Focus-style mode toggle + race band + "still racing?" | Global chrome | Outer + inner | Race |
| 6 | AI "suggest race mode" | Prompt | Outer + inner | Highway |
| 7 | Communication countdown | Inline card / sheet | Both | Both (5 vs 2 min) |
| 8 | Inbox triage / list + detail | Inbox | Outer / inner | Both |
| 9 | Review stage, RCA draft | Case page, Review | Inner | — |

## Decisions

Settled (Dave, 2026-11-28):
- The pre-release checklist and rollback thresholds stay **outside Watch**. Race mode is a
  Focus-style toggle with a reason.
- Rollbacks happen outside Watch. The SRE records them as **notes**, and nothing is posted in by
  webhook.
- **Watch needs only itself.** IRM, Grafana Cloud and Sumo Logic add paging, signal intake and
  correlation-ID link-outs when they're present, but no flow depends on them.
- **Assessment SLA defaults:** 20 min highway and 10 min race. These are defaults, and a Watch admin
  can edit them, like every timer (#77).
- **Tier clocks are maximums.** The AI T1 assistant (or a human T1) escalates the moment customer
  impact needs T2, which can be seconds in. The timer only forces the escalation if nothing has
  happened by the time it expires.
- **One number for the life of a case** (#76): `CASE-0000-0151` from the first signal through review
  and close. The stage is a badge, not part of the number.
