# Communications

ADR-055 (reviewable communication), ADR-051 (drafted update emails).

Customer and stakeholder updates are drafted, reviewed, and then sent or suppressed. Every edit is
a new numbered revision.

    wt --as t1a do CASE-0000-0007 email recipients=ops@customer.example
    wt --as t1a comm <id>                     # read it
    wt --as t1a comm <id> edit subject=... body=... recipients=...
    wt --as t1a comm <id> send                # or: suppress reason=...

## Two deadlines

- **Review window:** how long a person has to review the draft.
- **Communication SLA:** when the customer must have heard from us.

Editing doesn't extend either deadline. Send and suppress name the revision they act on, so
nobody sends a version they haven't seen: a stale one is refused with 409.

## The assistant's cadence (ADR-051)

While a case is an incident, the background worker (`make operations`) runs three cadences. Each
has its own flag (off by default; on in local dev), and its interval is in the timer catalog with
a highway and a race value (`wt timers`).

- **T1 progress nudge** (every 5 min, 3 in race mode): the T1 assistant posts what changed and the
  next step. Any human action answers it. After two nudges nobody answered, the incident escalates
  to T2 as `system:nudge`, through the same path a person uses.
- **Stakeholder update draft** (every 30 min, 15 in race mode): the assistant drafts the next update
  to the case policy's recipients and starts the review window. Edit it, send it, or suppress it.
  An untouched AI draft that isn't authorized to send itself lapses, and that counts as an
  unanswered nudge.
- **T2 digest** (hourly): open T2 incidents, which moved and which stalled, for the T2 on call.
  It's emailed to them if they have an address, and shown on the incident list and by `wt digest`.
  There's none in race mode.

## Automatic sending

A draft can be authorized to send itself when the review window expires, but only while the
`update_email_autosend` flag is on: that flag is the one kill switch for every auto-send. New
evidence revokes the authorization, so an automatic message never goes out with stale facts. An
AI-drafted message that sends itself is labeled in the history and in the email's footer.

## Delivery

Delivery goes through one email seam. `WATCH_DELIVERY_MODE=local` (the default) keeps a local
outbox with downloadable previews and sends nothing. `django` also sends through Django's email
backend: the console locally, and SES in the cloud once a sender is verified (ADR-058). Every
send has a receipt naming its transport, and announces `case.update_sent` to webhook subscribers.

## Status feeds

A customer can follow the updates sent to them without email: add `feed:<name>` to a draft's
recipients, beside or instead of addresses (ADR-078). A policy's recipient list can include a feed
too, which makes it the default for that policy's cases. Watch refuses a feed that doesn't cover the
case's customer, so an update can't reach the wrong customer, and an internal-only update never
reaches one at all.

When the communication is sent, the feed gets one entry: the case number, service, kind (initial,
update or resolved), subject, body and sent time. Nothing else about the case. The customer reads
their feed with their own `wf_` key (never a user's), with `wt feed --key-file <file>`,
`GET /api/feed/?after=<cursor>`, or the `list_status_updates` MCP tool. Where the `mcp_events` flag is on, an
MCP client can instead subscribe to the `status.update` event (MCP Events, beta) and be told as updates arrive. Subscribers are added in
the admin, and `manage.py feed_key <name> --write <file>` writes the key to a private file.
