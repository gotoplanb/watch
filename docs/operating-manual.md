# Watch: an operating manual

*For version 1.0. A long read, written to be read straight through or listened to. It describes
Watch as it runs in production. The local test setup works differently in a few places, and those
differences are kept together in an appendix at the end, so they don't blur the picture. For the
decisions behind each part, see `watch-adrs.md`; for the commands, `wt guide`.*

---

## Before anything else: what Watch is for

Watch exists to answer one question well, over and over, at any hour: *is something wrong for our
customers, and if it is, who is fixing it right now?*

Most of the time the answer is no. A monitor fires, a number crosses a line for a few minutes, a
customer writes in about something that turns out to be their own network. Watch is built so that
those moments cost almost nothing. A signal arrives, Watch looks at it, gathers evidence, and
either closes it quietly with the evidence attached or keeps watching. Nobody gets paged for a
false alarm, and nobody's incident numbers are inflated by things that were never incidents.

When the answer is yes, Watch changes posture. The same case becomes an incident. A clock starts.
Someone specific is paged, at a specific tier, with a brief that tells them why it's them. If they
can't fix it in the time that tier is allowed, it moves up. When it's fixed, someone says what
fixed it, and if it mattered enough, the case moves into review and becomes a root-cause analysis
that a senior engineer signs off section by section.

All of that is one case. It has one number from the first signal to the signed-off review, and
one history that never loses anything.

## The shop

The easiest way to hold Watch in your head is a repair shop, because that's the model it was
built from.

At the front of the shop is the **first responder, tier one**. Tier one's job is triage, not
diagnosis. A car rolls in making a noise, and the question is: is this safe to keep driving, or
does it need to pull over now? Route it, don't take the engine apart. In Watch, tier one is often
an automated assistant doing the first look, with a person able to step in.

Behind them is the **diagnostic technician, tier two**. That's the site reliability engineer, and
the person Watch is designed around first. Tier two owns the incident window end to end: reads
the codes, works out which system is affected and how far it reaches, owns any call with the
customer, and decides deliberately whether a specialist is needed.

Above them is the **shop foreman, tier three**. Tier three makes the strategic calls,
cross-system judgment, the things that need authority as much as skill. Tier three also signs off
the root-cause analysis. Nobody else can finalize one.

Alongside all three are **specialists**: the database person, the payments person, the one who
knows the vendor's SDK. You bring a specialist in for what they know. Bringing one in never
changes the tier, never pauses the clock and never hands the incident to them. The tier still
owns it.

And the shop has two ways of operating. Most days it's on the **highway**: things are healthy
unless an alert says otherwise. On release days, or any other window where you've chosen to take
risk, it's on the **race track**: healthy has to be proven, deadlines are shorter, and nothing gets
waved through. Watch calls these highway mode and race mode, and you'll meet both below.

## One case, four stages

Every occurrence in Watch is a **case**. A case has a number like `CASE-0000-0042` that it keeps for
life: eight digits in two groups of four. In conversation people say only the last group, "case
forty-two"; the first group keeps the number unique once there have been more than ten thousand
cases, so `CASE-0000-9999` is followed by `CASE-0001-0000`. Think of a raffle ticket: everyone
reads off the last few digits, and the rest of the number is there so no two tickets match. You can type the short form anywhere
Watch asks for a number. A case moves through up to four stages.

**Assessing** is the question stage: are customers affected? Automation does most of the work here,
gathering evidence, running saved checks, correlating related signals, and tier one can join in.

**Incident** is the restore-service stage. It begins at promotion, the moment someone, or a policy,
decides customer impact is real. Promotion doesn't create a new record. The same case changes
stage, and the incident clock starts then, at promotion, not when the first signal arrived, so
your response times measure response rather than how long the question took to answer.

**Review** is the learning stage. Not every incident needs one. A tier-two or tier-three engineer
marks a case for review when it's worth learning from, and reaching tier three marks it
automatically. When a marked case is resolved, it moves into review, where the root-cause analysis
is written and signed off.

**Closed** is the end. A case closes when its assessment finds no issue, when an unmarked incident
is resolved, or when tier three finalizes the review.

Everything that happens to the case, every note, every check result, every page, every escalation,
every draft and every approval, goes into one history in the order it happened. The history is
append-only: nothing is edited out of it. If something was wrong, you add a correction.

On the screen, the case page shows the stage track across the top, assessing, incident, review,
closed, with the current stage underlined and earlier ones ticked. A stage the case skipped, like
assessing for a case that arrived as an incident, is struck through.

## How signals arrive

A case starts with a signal, and signals come from many places.

Your own monitoring is the biggest source. A **Sumo Logic** monitor that alerts runs an automation
playbook, and that playbook's first step calls Watch. We'll come back to that pattern in detail,
because it's how the first real deployment works. **Prometheus and Grafana alerts** arrive through
an Alertmanager webhook. **Synthetic checks** from tools like Uptime Robot arrive through theirs.
**Supplier status pages** arrive through their own webhooks or by email. **People** write in by email,
and replies to Watch's own emails thread back onto the case they belong to. And a person can always
open a case by hand.

Watch is careful about duplicates in three ways.

First, every source's own event id is remembered while a case is open, so a retry of the same
delivery is recognized and doesn't open a second case.

Second, a **re-fire or a recovery** of the same condition finds the case that condition opened.
A monitor that flaps doesn't open ten cases, and a recovery notice is recorded as evidence. A
recovery never resolves an incident on its own, because "the alert stopped" isn't the same as "the
customer is fine".

Third, Watch keeps **one assessment per question**. If a second source reports trouble for the same
customer and service while an assessment is already open, it becomes evidence on that assessment
instead of a new one. Three monitors firing about the same checkout problem make one well-evidenced
case, not three thin ones.

One more thing worth knowing: Watch notices **silence**. A monitoring source that goes quiet for
longer than it should is itself a signal, because a monitor that stopped reporting looks exactly
like a healthy system.

## The assessment

When a signal opens an assessment, the case's first clock starts: the **assessment deadline**.
By default it's twenty minutes on the highway and ten in race mode. If nobody has concluded the
assessment by then, the tier-two on call is paged and the case is assigned to them. Automation is
trusted to do the legwork, but not trusted to let a question sit.

During the assessment, evidence accumulates. Saved diagnostic checks run against your telemetry
and record what they found, the observed value, the baseline and the sample count. A one-off HTTP
check can confirm that an endpoint answers. Screenshots and dashboard links can be pasted straight
into the history. If a supplier's status page is involved, Watch can capture it as evidence.
Policies, scoped by customer, service and supplier, decide which checks run and what happens next.

An assessment ends in one of three ways. **No issue**: the evidence shows no customer impact, and the
case closes with its evidence attached, out of every incident statistic. **Monitoring**: it's
inconclusive, or a supplier is still unstable, so the case stays open and rechecks itself on a
timer, thirty minutes on the highway, fifteen in race mode, without paging anyone. Or
**promotion**: impact is confirmed, and the case becomes an incident.

Whichever way it ends, the assessment is there to produce **an answer**: whose problem it is (ours,
a supplier's, or the client's, meaning a customer's own app or integration), how many it touches
(low, moderate or high impact, on the scale your deployment sets) and what kind it is (software or
environment). "Still checking" is not an answer. Impact none is one on its own: nothing is wrong.
Record it in the case's Answer panel, with `wt do answer`, or through the assistant; triage fills in
any part nobody has set. Watch times the first complete answer, and later the review grades each
part of it, so a quick answer only counts if it held up. The reports page shows time to answer,
answer quality and time to act side by side, never blended into one number.

The answer also decides what happens next. A supplier's problem drafts a message to the supplier,
ours drafts a bug (and, at moderate or high impact, pages the on-call engineer), and the client's
drafts a message to the client, each at the impact level that supplier or client asked for. Every
one is a draft with a short timer: the Routes panel on the case shows it counting down, and you can
send it now, edit it or cancel it. If nobody does, it goes when the timer runs out, so the right
people hear even when everyone is busy. Messages wait in the usual communications review.

While a case is open, Watch can also turn up the detail of the telemetry it's looking at. To save
cost, services usually run in **quiet mode**: a feature flag per service sets the lowest log level they
emit, so debug logs stay off. For each of the case's services that has a quiet-mode flag, Watch lifts
it (to debug, say) as soon as the case opens, and puts it back when the case closes, or after a time
limit if the case runs long. This is one of the few things Watch does without a draft: it changes only
what you can see, not what customers get, and it undoes itself. The Telemetry quiet mode panel on the
case lists each lift; you can restore one early or lift another service. If someone changes a flag by
hand while it's lifted, Watch leaves their change alone.

There's one deliberate exception to automatic promotion: **maintenance windows**. A maintenance
window is someone else's planned work: a supplier's scheduled upgrade, or a customer's. During the
window, signals about it still arrive and are still recorded, but automatic promotion holds,
because a third party's planned change producing expected noise shouldn't page anyone.

Our own planned work is never a maintenance window. Even when we tell customers "this is our
maintenance window", for us it's race mode, which comes later in this manual. The difference is
the whole point. When a vendor works on their system, their alerts are expected. When we change
our own, that's exactly when healthy has to be proven rather than assumed.

So a maintenance window isn't a mode either. It names the supplier or customer doing the work,
for a set time, and everything else carries on under highway or race as usual. If a supplier's
upgrade quieted everything, the unrelated outage that started during it would go unnoticed. But
it's shown the way race mode is. While a window is in effect, a strip under the mode band on every
page says whose maintenance it is and until when. If a vendor's window overlaps our own release,
you see two bars, the race band and the maintenance strip, and that pairing tells you a lot about
what's going on. Any responder can plan a window on the mode page, or with `wt maintenance`, and
end it early when the work finishes, which rechecks whatever it was holding straight away.

## The incident

At promotion, the incident clock starts at tier one, and tier one's on call is paged. Each tier
has a limit, the longest it may hold the case before it moves up on its own: fifteen minutes at
tier one, thirty at tier two and an hour at tier three on the highway; roughly half that in race
mode. These are maximums, not targets. The best escalation is often an early one.

The first thing a responder does is **acknowledge**: "I've got this." Acknowledging is important,
and it's worth being precise about what it does. It tells everyone a person has the case. It does
not stop the clock. The tier's limit keeps running, because the customer's problem keeps running.

From there, three things can happen.

The responder can **resolve** the incident, from any tier. Watch asks one question when you
resolve: what fixed it? That sentence matters more than it looks. It goes into the history, into
the next tier's briefing if there is one, and into the root-cause analysis, and it's what the
grading conversation later reads.

The responder can **escalate**. Watch asks why you're escalating, and that answer is optional,
because an escalation should never be slowed down by a form. But when you do say why, it travels:
the next tier reads it first.

Or the clock can run out, and the incident escalates itself. Watch records that as the clock's
decision, not a person's, which matters later when escalations are graded.

Escalation is handled by an engine, AWS Step Functions in the cloud, with one execution per
incident. You don't need to think about it, except to know that it's the reason escalation is
provable: every tier change is a recorded transition, made exactly once, and an escalation can't
happen twice or be lost. In the cloud, escalate and resolve commit a beat after you click; the
case page shows a small "sent to the escalation engine" notice and reloads when the commit lands.

### Who is paged, and how

Watch pages the person on call for the tier, from the on-call schedule. In deployed environments
the schedule lives in **Grafana IRM**, and Watch keeps a read-only copy that it refreshes every few
minutes. Pages are delivered through IRM too, grouped so that one case at one tier is one alert,
and cleared when the case leaves that tier. Each page is routed to the tier's IRM schedule, so
keep every tier's schedule covered: an empty IRM schedule pages nobody. A gap never stops anyone in
the tier, or above it, from acting on the case.

### Why you: the handoff brief

When a case reaches a new tier, an assistant writes that tier a **handoff brief**: what has
happened, why this tier is engaged, and what this tier should do now. It leads the case page,
marked with a small star, under the heading "Why you". The brief is written in the background, so
paging is never held up waiting for a model; while it's being written, the card says so and fills
itself in when it's ready. If the model fails, the card says that too, and points you at the full
history, which is always there.

### The tier-one assistant's nudges

Tier one's typical failure is drift: sitting on an incident without progress. So while a case is
at tier one, its assistant posts a **nudge** every five minutes, three in race mode: what has
changed since the last one, and the single next step.

Any human action answers a nudge: a note, an acknowledgement, an edit to a draft, anything. If two
nudges in a row go unanswered, the incident escalates to tier two, recorded as escalated by
unanswered nudges, through exactly the same path a person's escalation takes. In practice that
means an unattended tier-one incident moves up in about ten minutes, well before its fifteen-minute
limit, which is the point.

### Talking to customers and stakeholders

The first thing dropped under pressure is the status update, so Watch takes on the drafting.

Every communication goes through the same three steps: drafted, reviewed, then sent or suppressed.
Each draft has two separate deadlines. The **review window**, five minutes by default and two in race
mode, is how long a person has to look at it. The **communication SLA** is when the customer must
have heard from us. Editing a draft makes a new numbered revision and never extends either
deadline, and send and suppress always name the revision they act on, so nobody sends a version
they haven't seen.

While a case is an incident, the assistant drafts the next stakeholder update every thirty minutes,
fifteen in race mode, to the recipients set by the case's policy. Edit it, send it, or suppress it
with a reason. If nobody touches it before the review window ends, one of two things happens. If
the policy authorizes that list to send automatically, and the organization-wide kill switch
allows it, the draft goes out, labeled in the history and in the email's footer as drafted by the
AI assistant and sent automatically. If not, it lapses, and a lapsed draft counts as an unanswered
nudge.

Automatic sending is off unless an administrator turns it on, by policy and by the kill switch,
because it means a sentence nobody read can reach a customer. It's there for the updates where
speed matters more than polish, with the labeling and the audit trail to match.

### Specialists

From the case page, or over MCP, tier two can **engage a specialist**: a named person or a subject
area, like "Database" or "Payments", with a reason and the evidence they should look at. The
specialist acknowledges within their own short deadline, five minutes by default, does their work,
and records what they did and how they verified it. The incident's tier, its token and its clock
are untouched throughout. That's deliberate: a specialist adds knowledge; ownership stays with the
tier.

### Tier two's hourly digest

Tier two's typical failure is fragmentation: several incidents, none owned end to end. Once an hour,
while incidents are open at tier two, the tier-two on call gets a **digest**: which incidents moved
in the last hour and which stalled. It's emailed to them, and shown on the incident list. There's no
digest in race mode, because nobody reads an hourly summary in the middle of a release.

Tier three gets nothing recurring. Tier three's surface is the brief.

## Highway and race

Most of the time Watch runs in highway mode. Race mode is for the windows when you've chosen to
take risk, a release, a migration, a vendor cutover, and want healthy to be proven rather than
assumed. Any planned work of our own is race mode, including what customers hear about as our
scheduled maintenance. A third party's planned work is a maintenance window instead, and the two
can be on at once.

**Switching.** A tier-two or tier-three engineer switches into race mode from the Operating mode
page, or with `wt mode race`, or by asking their AI assistant, and must give a reason, which
everyone will see. Switching back to highway needs a reason too: the all-clear.

**What changes.** A hazard-striped band appears across the top of every page, with the word "race
mode", the reason, who started it and when. On a phone it shrinks to the flag and the words. Every
deadline in Watch takes its race value: the assessment deadline halves, tier limits roughly halve,
nudges and update drafts come faster, review windows shorten. The escalation engine reads the same
values, so the cloud clock tightens too. The triage assistant's "this is a false positive" calls
need a person to confirm them. And the tier-two digest goes quiet.

**What never happens.** Race mode never switches itself, in either direction. After four hours,
tier two and three are asked "still racing?" on every page, and answering resets the question; it
never times out into highway. Triage may *suggest* race mode, after three real internal faults in
half an hour, for instance, which usually means a release has gone wrong. The suggestion shows as
a dashed banner saying plainly that it's a suggestion, not a mode change. Starting race mode
accepts it; dismissing it needs a reason. Both answers are recorded, so the suggestions can be
judged later like any other call.

## The review: writing the root-cause analysis

When a case marked for review is resolved, it enters the review stage, and the root-cause analysis
is written.

The analysis has ten **sections**: the summary, the impact, the timeline, the root cause, the five
whys, the contributing factors, the detection gaps, an audit of whether the escalations were
correct, a classification of the defect, and the corrective actions. Each section has its own
state: empty, an AI draft waiting to be checked, drafted, changes requested, or approved.

Tier two does most of the writing. With one action the AI drafts every empty section from the
history, and those drafts arrive marked "check it": proposals, not text, until a person applies
them. Tier two edits, applies, curates evidence into the timeline, each entry linked back to the
original event in the history, assigns corrective actions with an owner and a due date, and sends
the analysis to tier three. There's a deadline for that: twenty-four hours from resolution by
default.

Tier three reviews section by section. They can approve, or request changes on a section with a
note, which sends it back. "Approve everything that's ready" is a single action, and it tells you
exactly what it skipped and why: this one has changes requested, that one is still an unapplied
draft. If a section is edited after approval, it needs approving again. Only when every section is
approved, and the incident is resolved, can tier three **finalize** the analysis, which closes the
case and locks it.

Corrective actions outlive the case. Each has an owner and a state, and marking one done requires a
note on how it was verified.

**Exports.** There are two PDFs. The internal one has everything. The partner version, the one you
send a customer, keeps to plain language: the summary, the impact, the timeline, the root cause and
the corrective actions, without names, internal links, the escalation audit or the five whys. It
can only be exported once the analysis is final and someone has recorded legal clearance, who
cleared it and how. Watch doesn't scrub names from free text, so the people writing the external
sections keep them plain, and legal clearance is the check. Every export is recorded in the
history.

## Grading escalations: a conversation, not a scoreboard

The operating model's central measure is escalating *correctly*: not fast, and not rarely.
Escalating what you could have fixed spends the next tier's time; holding onto what you can't fix
spends the customer's. Watch helps a team learn which is which, after the fact, in two halves.

**Timing is measured, never argued.** For every escalation, Watch knows how long the tier held the
case against that tier's limit, in the mode it was in at the time. An escalation is on time; late,
if a person escalated after eighty percent of the limit; or unattended, if the clock or unanswered
nudges did it.

**Judgment is a conversation.** After an incident resolves, a tier-two or tier-three engineer sits
down with an AI assistant, usually Claude over MCP, which follows a grading guide that's stored with
Watch's code. The assistant reads the case's escalation record: each tier exit, who made it, the
stated reason, the time in tier, what fixed it in the end and at which tier, and the triage
assistant's own calls. It proposes a grade for each person's escalation, warranted, premature or
undetermined, with a one-line reason drawn from the record, and talks it through. Premature means
the fix was within the escalating tier's own role and the reason doesn't show why they couldn't do
it. Undetermined is a real answer, used when the reasons are empty or the evidence thin, instead of
a guess. The person agrees, changes it or skips it, and only what they agree on is recorded.

The triage assistant is graded on exactly the same terms, correct, missed or undetermined. It gets
no special treatment for being software.

Grades are append-only. A later grade replaces an earlier one in the reports, and nothing is
edited. And who sees what is deliberate: the reports page shows rates per tier only, never per
person, and each responder sees their own grades on their settings page. Grades never feed paging,
routing or permissions. They exist for learning.

## Working with an AI assistant

Watch is built on the assumption that a person usually has an AI assistant beside them, and that
the two should be able to do everything together.

The principle is simple: **every action in a case's life can be done over MCP alone**, from opening
a case from a raw signal, through evidence, promotion, acknowledgement, escalation, communication,
specialists and resolution, to drafting, reviewing and finalizing the analysis and grading the
escalations. A test in Watch's own suite enforces it: if someone adds a case action without its MCP
tool, the build fails, and another test drives a whole case from first signal to finalized
analysis using nothing but MCP.

Connecting is a matter of copying two values from your settings page, the MCP address and your
personal key, into your assistant. From then on the assistant acts as you, with exactly your
permissions: if you can't escalate a tier-three case, neither can it, and everything it does is
recorded in the history under your name.

In a chat app that can draw them, such as Claude on the web, on the desktop or on an iPhone, Watch
also answers with a **card**. A case shows its stage and tier, the tier's SLA clock counting down,
the escalation ladder, any draft waiting in review with its own countdown, what customers have said
about impact and recovery, and the latest history. A list of cases opens any case with a tap. The
drafts waiting for review count down to when Watch sends or holds each one, and a tap opens the
draft in full. The report shows the headline numbers, incidents per day and where they came from,
and a resolved case opens its escalation record: each tier against its time limit, ready to grade.
Back returns to where you were, and Refresh redraws. The action buttons (Acknowledge,
Escalate, Resolve, Send it now, Edit it, Don't send) don't act by themselves: they put the request
in the chat as if you'd typed it, naming the tier or the draft's version you were looking at, and
the assistant confirms before it does anything. Apps that can't draw cards, Claude Code in a
terminal for example, get the same answers as text.

There's a command-line tool too, `wt`, which acts as you over the same API, with the same personal
key. It's how features are built and tested first, before MCP and before the browser, and it's also
how to learn Watch: `wt guide` explains every part of it in plain language, by topic, without
needing a server.

## Hooks: telling other systems

Watch is a peer of the other systems around it, not their master. A signal comes in, and events go
out. Those outgoing events are **hooks**.

A hook is a signed web request that Watch sends to another system when something happens to a
case: it was opened, concluded, promoted, acknowledged, escalated, resolved, moved to review or
closed, or an update was sent; or race mode started or ended. Each event carries a snapshot of the
case, and a hook can be limited to the cases it cares about: only cases from Sumo, say, or only
severity one and two, or only tier three. Every request is signed with a secret the receiver checks.
If a delivery fails, Watch retries it with a growing pause between attempts, and every attempt is
logged on the Hooks page.

Hooks only react. They can't block a case or change it. If another system needs to change a case,
it comes back in through the API like anyone else.

Only an administrator can add or remove a hook, because a hook is a standing instruction to send
case data somewhere.

## The Sumo Logic pattern, and the dead man's switch

The first real deployment pairs Watch with Sumo Logic and Grafana IRM. It's worth walking through,
because it shows how Watch is meant to sit among other tools.

Sumo Logic has many monitors already. When one alerts, it runs an automation playbook, and the
playbook's first step is a call to Watch: here's the alert, its id, the monitor's name, whether it's
active or resolved, and whatever context the alert carries.

Watch answers that call immediately, in a few hundredths of a second, before it does any assessing:
here's the case this alert opened or joined, its stage, and its page group, the key Watch will use
if it ever pages Grafana IRM about it. The playbook can stop right there. From that moment Watch
owns the question: it assesses, gathers evidence, promotes if impact is real, and pages Grafana IRM
directly.

The playbook keeps one more step: a **dead man's switch**. If Watch doesn't answer, because it's
down, or times out, or errors, the playbook pages Grafana IRM itself. An outage of Watch can never
mean a silent alert.

Both paths page with the same key, built from Sumo's alert id. So in the rare case that both fire,
Watch received the call but Sumo never saw the answer, IRM shows one alert, not two pages for the
same problem.

And once Watch has answered, the assessment deadline is the backstop: if nobody concludes in time,
tier two is paged anyway.

## When Watch itself is down

Watch has a public **status page**, hosted separately from the application, so that it stays up
when the application doesn't. It shows one of three honest states: all systems operational;
degraded, naming the dependency that's down; or unreachable, which says plainly that the page may be
stale and tells you to follow your team's documented fallback for live incident work until Watch is
back. A page that stays up must never imply that everything behind it is fine. The status page is
plain HTML with nothing loaded from anywhere else, so that it renders even when the rest of the
internet around it is having a bad day. It also carries a small form for anyone to report a problem
or submit a session id for a check, no sign-in needed.

## Using Watch on the iPhone Duo

Watch's screens were designed first for a folding phone, the iPhone Duo, because that's where an
on-call engineer actually meets an incident.

**Folded**, on the outer screen, the case page answers three questions and gives you two thumbs.
What is it: the title, the stage, the severity. Why me: the brief. How long do I have: the clock, in
large numbers. Below them is the history, and pinned above the bottom edge are two buttons,
Acknowledge and Escalate, sized for a thumb.

**Unfolded**, the page becomes two panes. On the left are the brief, the composer for adding to the
history, and the history itself. On the right is the case panel: the clock, the actions, any
communication counting down to send itself, the assessment, the decisions, and the links. The page
lays itself out by the space it has, not by the device, so the same page works in portrait and
landscape, on a laptop, and on an ordinary phone.

Light and dark follow your phone's setting, and there's a switch in the header if you want the
other.

## For administrators

A few things are yours to set.

**Timers.** Every deadline Watch keeps is on the Timers page, grouped by stage, with its highway and
race values side by side and what happens when it runs out. Changing a value needs a reason, which
is recorded with who changed it and the old and new values. A change applies the next time that
timer starts; deadlines already running are never rewritten.

**Policies.** Assessment policies, scoped by customer, service and supplier, decide which checks run,
whether no-issue cases close automatically, whether confirmed impact promotes automatically, who
receives communications, and whether those communications may send themselves.

**Flags.** The assistants are behind feature flags, each off by default: the tier-one nudges, the
update drafts, the tier-two digest, and the kill switch for automatic sending. Turn them on per
environment when you want them.

**Hooks**, as above, are admin-only.

**Subject areas** list your specialists by what they know, so tier two can engage "Database" rather
than remembering who's on call for it.

## A night, start to finish

Here's how it fits together on an ordinary bad evening.

At twenty past eight, a Sumo monitor on the checkout error rate alerts. Its playbook calls Watch,
which answers at once: a new case, assessing, page group ready. The playbook stops.

Watch's policy for checkout runs two saved checks. The error rate is at three percent on the loyalty
pricing path, against a baseline of a tenth of a percent, over a healthy sample. Two minutes later a
synthetic check on the same customer's checkout fails, and joins the same case as evidence rather
than opening another. The triage assistant classifies it as a real, internal fault, and the policy
promotes the case: it's an incident now, at tier one, and the incident clock starts.

The tier-one on call is paged through Grafana IRM. Five minutes pass without a response, and the
tier-one assistant posts its first nudge: three new entries since the case opened, next step,
acknowledge the incident. The on-call person acknowledges from their folded phone with one thumb,
adds a note that the deploy at fifteen past looks suspicious, and escalates with a reason: needs
tier two to own the rollback decision.

Tier two's phone lights up. They unfold it. The brief is already at the top: what happened, why
tier two, what to do now, including tier one's note about the deploy. They take ownership, engage
the payments specialist about the pricing cache, and see the assistant's first stakeholder update
counting down in the side panel. They edit one sentence and send it.

The specialist flushes the loyalty pricing cache and records it. It doesn't help. Tier two rolls
back the release, outside Watch, and records that as an action. Five minutes later the error rate
is at baseline, and they resolve the incident: what fixed it, rolling back release 2026.48. Because
they had marked the case for review, it moves into the review stage.

The next morning, tier two asks the AI to draft the root-cause analysis, applies most of the drafts,
rewrites the root cause in their own words, curates the first hard signal into the timeline, assigns
a corrective action to run migrations before deploys, and sends it to tier three. Tier three
requests one change, the deploy time in the five whys, approves the rest, and finalizes once it's
fixed. The case closes. Legal clears the partner version, and tier two exports it for the customer.

At the end of the week, tier two sits down with Claude and the grading guide. Tier one's
escalation: warranted, the rollback needed tier two's authority. Timing: on time. The triage
assistant's classification: correct. Two grades recorded, both visible only to the people they're
about and in the tier rates on the reports page.

On release day the following Tuesday, tier two starts race mode before the deploy, with a reason:
release 2026.49, checkout pricing. Every page gets the band. The clocks tighten. Nothing goes
wrong, and forty minutes after the deploy, with the error rate flat, they give the all-clear and
the shop goes back to the highway.

---

## Appendix: running Watch locally, for testing

Everything above is how Watch runs in production. There's also a local version, started on a
laptop with `make dev`, and it exists for building and testing Watch, not for running incidents. It
behaves the same way in every rule that matters: the stages, the clocks, who may act, and what gets
recorded. What differs is everything that would otherwise reach a real person or a paid service.
Here are the differences, in one place, so they don't get mistaken for how production works.

**The people are made up.** The local database comes with seeded users, two per tier, named t1a
and t1b, t2a and t2b, t3a and t3b, plus an administrator. Their passwords come from the local
settings file. The `wt` tool can act as any of them, which is how a single developer plays every
role in a case.

**Pages go to ntfy, not Grafana IRM.** ntfy is a simple push-notification service: each person, and
each tier, has a topic you can subscribe to on your phone to watch pages arrive. Locally, the
on-call schedule is edited in Watch itself, and if nobody is on call for a tier, the page goes to
that tier's shared topic. None of that is how production pages. In production, IRM owns the
schedule and the delivery, and an empty schedule pages nobody.

**Email never leaves the machine.** Stakeholder updates and digests land in a local outbox, where
the receipt is the record, or are printed in the server's log. In production they go out by email.

**The AI is a stand-in.** By default the assistants write predictable placeholder drafts, which is
what keeps the tests repeatable. They can also be pointed at local models running on the same
machine. In production the assistants use Claude, inside the cloud account.

**The assistants are switched on.** In production each assistant is off until an administrator
turns its flag on. The local flag files turn them all on, so they can be tested.

**The escalation clock runs on the laptop.** In production, a cloud workflow keeps each incident's
clock. Locally, a background worker does the same job, and an emulator of the cloud workflow is
available for the tests that need the real thing.

**The status page is served locally, too.** In production it's hosted apart from the application;
locally it's just another page on the laptop.

If you find yourself reading something local into production, or the other way round, this
appendix is the place to check.

---

*This manual describes Watch 1.0. When behavior changes, the change is recorded in an ADR, the
`wt guide` topics, and here.*
