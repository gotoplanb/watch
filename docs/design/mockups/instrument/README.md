# Direction A: "Instrument"

Watch #75 mockup direction. Built from `docs/design/flow-narratives.md`, race beat 20:34: the
paged incident at T2.

## The idea

A dark instrument panel. Quiet by default, with one number that matters: **the clock**. Every
meaning has exactly one semantic token (status, tier, severity, and the actor who wrote a history
line), so the same thing looks the same on every page. Race mode isn't a different theme. It's a
**posture** on the same theme: a hazard-striped band with text and an icon (not color alone), and
the clock bar switches from the tier color to race amber.

## Files

| File | What it shows |
|---|---|
| `paged-incident.html` (`preview.png`) | Dark theme. The paged incident at T2 in four Duo frames, highway and race |
| `case-lifecycle-light.html` (`preview-lifecycle-light.png`) | Light theme. CASE-0151 through **Assessing → Incident → Review**, each stage folded and unfolded |
| `more-screens-light.html` (`preview-more-screens-light.png`) | Light theme. Review editing and T3 approval, PDF export (sheet + the external PDF), **Closed**, the **inbox**, and the **race-mode switch** (sheet, AI suggestion, "still racing?" + all-clear) |

## Review, approval and export

- **Every RCA section is a tappable card.** Folded, it opens full screen: text, comment thread, and
  *Approve section / Request changes* in the thumb bar. Unfolded, it edits in place while the right
  pane becomes the T3 review panel (per-section states, comments, *Finalize*).
- **Approval is per section.** *Finalize RCA* stays disabled until every section is approved, and
  finalizing moves the case to Closed.
- **Export is a choice of version.** The **external** PDF is written for the partner, with plain
  language and no names, internal links, escalation audit or five whys. The **internal** PDF is the
  full RCA. External export needs the RCA final and legal clearance, and every export is recorded
  in the case history.
- *(open)* How the PDF is rendered server-side, for example the same partial with `print:`
  utilities through WeasyPrint or a headless browser.

## One case, three stages

The number, URL, header and history stay the same, and the stage decides what's prominent. An
inner-screen stage track (`✓ Assessing › Incident › Review › Closed`) makes promotion read as the
same case moving on. Each stage has one clock and one primary action:

| Stage | Hero | Clock | Primary action |
|---|---|---|---|
| Assessing | Signal, diagnostics, AI classification | Assessment SLA (20 min highway, 10 min race), then T2 is paged | Promote |
| Incident | Tier, handoff brief | Tier SLA, the longest the tier may hold the case | Acknowledge / Escalate |
| Review | RCA document; AI-drafted sections marked "check it" | Internal SLO to get it to T3 | Send to T3 (only T3 finalizes) |

## What the mockup claims

- **One partial, every posture.** `paged-incident.html` renders the identical case markup in four
  frames. Only the frame size and `data-mode` differ. Layout uses **container queries**
  (`@inner:`), so the partial reflows inside any box. That fits HTMX swaps, and unfolding keeps the
  same URL and DOM.
- **Folded = three answers and two thumbs.** What is it (title, stage, severity), why me (handoff
  brief), how long (T2 clock). Then *Acknowledge · Escalate* in a bottom bar above the safe area.
  The composer and the decision panel stay hidden until you unfold.
- **Unfolded = two panes.** History and composer on the left; on the right, the incident panel:
  clock, actions, communication countdown, specialists.
- **Actors are legible.** Human, AI (✦, violet) and system/signal lines are visually distinct.
  Link-outs ("View in Sumo ↗") are small secondary links, so the card is complete without them.

## Tokens (`tailwind.config.js`)

Tokens resolve through CSS variables that the config itself emits (`addBase`), so the same class
list renders dark or light from `<html data-theme="dark|light">`. Light values meet AA on white.
`surface / panel / raised / line / ink / muted / accent`, `status.*` (including `review`), `tier.t1–t3`, `sev.p1–p4`,
`actor.human|ai|system`, `race.*` and `bg-race-stripes`. Screens: `inner` 640, `desk` 1024
(the same values as containers). Variants: `race:` and `highway:` keyed off
`<html data-mode="…">`. No hand-written CSS (ADR-039). `input.css` is only the three
`@tailwind` directives.

## Rebuild

```sh
npm i -D tailwindcss@3.4.17 @tailwindcss/container-queries@0.1.1
npx tailwindcss -c tailwind.config.js -i input.css -o build.css
```

Both HTML boards are standalone: the compiled CSS is inlined, so it opens from disk.

## Not yet mocked in this direction

The full incident list (dense, paginated), reports, schedule and the timers admin screen (#77).
