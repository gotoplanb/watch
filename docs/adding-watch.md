# Adding Watch to Sumo Logic and Grafana IRM

For engineering and operations leaders deciding whether to run Watch. It assumes the stack Watch is
built and tested against: **Sumo Logic** for telemetry, **Grafana IRM** for on-call and paging, **Slack**
for conversation and **Jira** for follow-up work. It describes that stack without Watch, then with it,
and what Watch costs and gives back.

## Without Watch: Sumo Logic and Grafana IRM

This is a complete incident setup on its own. Watch is designed so that it stays one.

```mermaid
flowchart LR
  apps[Your services] -->|OpenTelemetry| sumo[Sumo Logic<br/>logs, metrics, traces, monitors]
  sumo -->|alert webhook| irm[Grafana IRM<br/>schedules, escalation chains, paging]
  irm -->|push, SMS, phone| people[On-call responders]
  irm <--> slack[Slack]
  people --> jira[Jira<br/>follow-up work]
```

| Need | Covered by |
|---|---|
| Collect and search telemetry, alert on it | Sumo Logic |
| Who is on call, and rotations | Grafana IRM schedules |
| Page someone, escalate if nobody acknowledges | Grafana IRM escalation chains |
| Talk during an incident | Slack (IRM's Slack integration) |
| Track follow-up and problem work | Jira |

What this setup doesn't do: decide whether an alert matters before it wakes someone, check with the
suppliers you depend on and the customers who depend on you, draft the updates people expect, or
explain afterwards whether escalation went well. Today those are done by hand, mostly by email.

## With Watch

Watch is an enrichment service that runs in your own AWS account. Alerts reach it first. It assesses
them, and pages through IRM only what needs a person.

```mermaid
flowchart LR
  apps[Your services] -->|OpenTelemetry| sumo[Sumo Logic]
  sumo -->|playbook calls Watch| watch[Watch<br/>in your AWS account]
  sumo -.->|only if Watch doesn't answer| irm
  suppliers[Suppliers' status and feeds] --> watch
  email[Email reports] --> watch
  watch -->|pages by tier| irm[Grafana IRM]
  irm -->|schedules, read-only copy| watch
  irm --> people[On-call responders]
  watch <-->|status feeds, verification| customers[Customers' systems]
  watch <-->|MCP| harness[AI harness<br/>Sumo agents, Claude]
  watch --> bedrock[Amazon Bedrock<br/>same account]
```

**A way to picture it.** Imagine a responder working with an AI agent in Claude Code, with MCP
connectors to Sumo, IRM, the suppliers' status pages and the customers' feeds. Together they gather
evidence, decide what's wrong and tell the right people. Watch is that pairing made standing and
autonomous: it orchestrates on its own, around the clock, and whoever is on shift can step in at
any point to edit or steer it. When nobody steps in, it carries on within limits you set: the clock
escalates unanswered pages, a drafted update can go out when its review window ends (a setting, off
by default), and triage acts alone only where its graded record has earned it. What it may do
without asking is set by class: it may make its own view more detailed (for example, turning a
service's debug logs on while a case is open), it drafts anything that reaches other people, and it
never changes production; restarts and rollbacks stay with a person (ADR-087).

This is also the test of whether you're ready for it. Watch grew out of running incidents exactly
that way, a person and an agent with connectors, and seeing the benefit. If your team already
works like that, Watch is the next step: the same practice, always on. If it doesn't yet, start
there; the orchestration Watch automates is easier to trust once you've done it by hand.

What stays the same: Sumo still holds the telemetry, IRM still owns the schedules and delivers every
page, and Slack and Jira are unchanged. Watch adds a layer; it doesn't replace any of them.

## What it improves

An **answer** is three things about a signal, each a choice from a short list:

| Part | Choices | Why it matters |
|---|---|---|
| Responsibility | ours, a supplier's, or the client's (a customer's own app or integration) | who has to fix it |
| Impact | low, medium or high | how urgent it is; you set the thresholds (for example under 5%, under 20%, or most users affected) |
| Fault domain | software or environment | a bug for engineers, or infrastructure for a specialist |

"Still checking" is not an answer. Watch is built to move three measures:

- **Time to answer:** from the first signal until all three parts are set.
- **Answer quality:** whether each part held up, graded afterwards.
- **Time to act:** from the answer until the right people have it.

They are reported side by side, never blended into one score. Timed alone, a team learns to answer
fast and wrong; graded alongside, a fast answer counts only if it was right.

The answer decides the action:

| Answer | Action |
|---|---|
| A supplier's, low impact | Watch it; usually transient |
| A supplier's, medium or high | Tell the supplier now, with the evidence |
| Ours, low impact | Open a bug; nobody is paged |
| Ours, medium or high | Page the on-call engineer and open a bug; the fault domain says whether it's infrastructure or code |
| The client's | Tell the client, with the evidence; it may be a defect in a release of their app. How, and at which impact levels, is set per client: email for some, a phone call for others, for example under a support plan |

*Built: the three parts, the impact scale, grading each part, the three measures in reports
(ADR-085), the routes, each a draft with a timer (ADR-086), and telemetry quiet mode lifted while a
case is open (ADR-088). Not yet: phone calls for clients.*

- **Assess before paging.** A signal opens an assessment, not an incident. Watch gathers evidence
  (your own traces, the supplier's status, matching signals from other sources) and promotes it only
  when there is real impact. Fewer people are woken for noise, and repeats of one condition stay on
  one case.
- **Triage that shows its working.** A routing matrix decides the common cases; an AI fallback
  classifies the rest, and code, not the model, decides what happens. Every decision is recorded and
  can be graded, and the AI earns more autonomy only from good grades.
- **Upstream and downstream checks.** Watch follows suppliers' status pages and feeds and publishes
  status feeds that customers' systems and assistants can read and answer, including "are you
  affected?". This is the part most incident products don't cover, and where email does the work
  today.
- **Drafts, not blank pages.** Customer updates, handoff briefs and RCA drafts are written from the
  case's evidence and wait for a person to review them before anything is sent.
- **Escalation you can review.** Each escalation and triage decision is graded afterwards, timing
  from timestamps and judgment by a reviewer, so the process improves on evidence.
- **Works from the chat.** Every action is available over MCP, so responders can run a case from an
  AI harness (Sumo's agents, Claude) as well as the web UI or the `wt` CLI.

## What it costs

- **AWS.** Watch runs as a small stack: containers, Postgres, Valkey, Step Functions, Lambda, SES
  and S3. The lean profile (public subnets, single-AZ database) runs about $60–90 a month; the
  private, Multi-AZ profile costs more, mostly for NAT gateways and the database (ADR-015). Size it
  for your own traffic.
- **AI.** Model calls go to Amazon Bedrock in the same account, so they bill there under your
  existing AWS agreement, with no AI add-on per seat. The fallback is called only for signals the
  routing matrix doesn't decide.
- **People.** Someone owns deploying and upgrading it, and Watch's own health is monitored (below).
  Responders learn one more surface, though it can also be reached from chat.
- **Data.** Watch keeps case history, reports received by email and their attachments, and
  evidence. Decide how long you keep them, as you would for any incident record.

## If Watch isn't there

The design assumes Watch can fail, or that you stop running it:

- **Paging survives an outage.** The Sumo playbook's first step calls Watch; if Watch doesn't answer
  or returns an error, the playbook pages IRM itself (a dead man's switch). Watch's own health alerts
  go to IRM directly, not through Watch.
- **Schedules live in IRM.** Watch reads a copy, so who is on call never depends on Watch.
- **Escalation without Watch.** IRM's chains notify by tier while Watch keeps the clock. We
  recommend also configuring IRM chains that escalate on their own timers for the dead man's switch
  route, kept in Terraform beside the rest of IRM, and switching to them in a drill. *(Recommended;
  not yet in the reference configuration.)*
- **The code is yours.** Watch is MIT No Attribution: you can use, change and keep it with no
  obligations, whatever happens to the project or its author.

Removing Watch leaves you with the baseline above, not with a gap.

## Questions your CTO will ask

**Why not buy this?** Incident products assume one company serving its own customers. Watch is for a
company in the middle, with suppliers above and customers below, which has to check health in both
directions. That part isn't sold well-integrated today, and the AI features that exist are usually
priced as add-ons and run in the vendor's cloud.

**Why open source?** Incident response is rarely what sets a company apart, and shouldn't be
something unique to it. A shared engine with your own configuration on top (routing rules, email
routes, IRM settings) is how teams already run tools like SonarQube. Keep your configuration in a
private repository; the public one holds no company data.

**Does our data leave our account?** Watch runs in your AWS account (use the private profile to keep
it off public subnets), and its models run on Bedrock in the same account. Telemetry stays in Sumo;
IRM receives what a page carries: the case, its tier and who it's assigned to.

**What if the person who set it up leaves?** See "If Watch isn't there": paging and schedules don't
depend on Watch, and the code is permissively licensed. Keep the IRM fail-safe in Terraform and
drilled.

**What happens when Sumo or Grafana build this themselves?** Use theirs. Watch's features are meant
to move into the platform as it grows; retire each part of Watch when the platform does it natively.

**How will we know it's worth it?** Run Watch beside the baseline for a quarter, on the same
signals, and compare time to answer and answer quality, people paged for noise, and the email it
takes to check with suppliers and customers.
