# Watch 1.0 — release video: shot list and narration

About 5 minutes, 1080p. Cards are Zero Mission dark (ink `#0B0B0D`, paper `#F2EEE7`, one pink
accent `#FF3CAC`, Inter); texture only behind titles. Clips are Watch's own UI, recorded locally
against demo data (`make demo`). Narration is a draft: no audio until it's approved and a voice is
chosen.

| # | Shot | Source | ~sec |
|---|------|--------|------|
| 1 | Title card: **Watch 1.0** | card | 8 |
| 2 | Why: the auto shop | illustration | 30 |
| 3 | Where Sumo stops and Watch starts | illustration | 30 |
| 4 | The Sumo playbook → Watch → IRM pattern | illustration | 25 |
| 5 | Card → clip: assessment first | new storyboard | 30 |
| 6 | Card → clip: the case at the incident stage | case-incident | 35 |
| 7 | Card → clip: the same case, folded | case-folded | 15 |
| 8 | Card → clip: race mode | race-mode | 25 |
| 9 | Card → clip: the review | rca-review | 30 |
| 10 | Card → clip: the public status page | status-report-form | 20 |
| 11 | Closing card | card | 8 |
| 12 | Call to action | card | 20 |

---

## Narration

**1 · Title.** *(card: "Watch 1.0 — Sumo tells you something's wrong. Watch makes sure the right
person owns it, on time, and that you learn from it.")*

> This is Watch 1.0, from Zero Mission.

**2 · Why: the auto shop.** *(illustration: a shop with three bays: the overnight mechanic, the
diagnostic technician, the shop foreman, and the specialists on the wall)*

> Think of operations as an auto shop. Most of the time the cars drive themselves, and we respond
> when the check engine light comes on. That's highway mode. During a release we're on the race
> track, and we flip the assumption: healthy has to be proven, not assumed. That's race mode.
> The shop has tiers. The overnight mechanic decides whether the car is safe to drive. The
> diagnostic technician owns the job end to end. The foreman is called when it's genuinely beyond
> the tech, not because someone is nervous. Watch is the shop floor those people work on.

**3 · Where Sumo stops and Watch starts.** *(illustration: one line from left to right: Sumo:
detect, alert, query; then Watch: assess, own, escalate, communicate, review)*

> Sumo Logic is very good at seeing: the logs, the metrics, the monitor that fires. What happens
> next is human. Is this real? Who owns it? Did we escalate for the right reasons, and did we tell
> the customer in time? Watch picks up where the alert leaves off, and it keeps the record: one
> case, one number, one history, from the first signal to the last lesson.

**4 · The pattern.** *(illustration: Sumo monitor → playbook → Watch (answers in under a second)
→ Grafana IRM; and a dashed "dead man's switch" from the playbook to IRM)*

> A Sumo monitor runs a playbook, and its first step calls Watch. Watch answers in under a second
> with the case it opened, and does the thinking inside. When Watch is up, Watch pages Grafana IRM.
> If Watch ever doesn't answer, the playbook pages IRM itself. Both use the same grouping key, so
> nobody is paged twice.

**5 · Assessment first.** *(card: "Assessment first: is the car safe to drive?")*

> Not every signal is an incident. Watch opens an assessment first, runs the saved checks, and
> records a conclusion with its evidence. Only then does it become an incident, or close as no
> issue, with the customer told either way.

**6 · The case at the incident stage.** *(card: "One case, from first signal to last lesson")*

> At the incident stage, tier one acknowledges. That doesn't stop the clock. Escalating asks for a
> reason, because every escalation is reviewed for correctness. And the next tier doesn't start
> cold: the handoff brief leads the page, telling them why it's theirs.

**7 · Folded.** *(card: "Built for the phone in your hand")*

> On a folded phone it's the same case: the clock first, then why you, then two thumbs for
> acknowledge and escalate.

**8 · Race mode.** *(card: "Race mode: healthy must be proven")*

> Tier two starts race mode with a reason. Every page carries the band, the deadlines tighten, and
> when the window's done, the all-clear switches back.

**9 · The review.** *(card: "The review: closing the loop on your own work")*

> Every bridge gets a root cause analysis. Tier two drafts it with AI help, section by section, and
> sends it to tier three. Tier three approves what's ready and finalizes, which closes the case.

**10 · The status page.** *(card: "A public status page that stays up")*

> And the public status page is plain and self-contained, so it works when everything around it
> doesn't. Anyone can report a problem without signing in, and it opens a case in Watch.

**11 · Closing.** *(card: "Watch 1.0", the tagline)*

> Watch 1.0. Highway mode by default, race mode when it counts, and a shop that learns from every
> job.

**12 · Call to action.** *(card: Zero Mission lettermark; "MIT No Attribution · github.com/gotoplanb/watch"; "Help running it? zeromissionllc.com · Sumo Logic value-added reseller")*

> The code is open source under the MIT No Attribution license. Get it on GitHub to inspect it or run
> it yourself. And if you'd like help running or operating it, talk to us at Zero Mission. We're a
> Sumo Logic value-added reseller, and we can set up Watch, or work with your other tools to get the
> most out of Sumo Logic.
