# Signals and outcomes

What comes into Watch, how it gets there, and what we expect to happen next. This is the
catalog that scenarios, seed data and `wt` checks should be written against. Decisions it
made here are recorded as ADR-057 (synthetic monitoring) and ADR-058 (email in and out).

## The rule every signal follows

A signal is a **question, not an answer** (ADR-054). "Square is degraded" or "a synthetic check
failed" asks *are our customers affected?* Watch answers it with our own evidence before anyone
is paged for an incident.

We sit in the middle: customers depend on our services, and our services depend on suppliers
(Square for payments, GitHub, inventory providers). A supplier problem is not automatically our
incident. It becomes one when our own telemetry shows customer impact.

```
 supplier / monitor / person                      Watch
 ───────────────────────────        ┌──────────────────────────────────────────────┐
 Sumo alert ──────── webhook ──┐    │  signal ─► assessment(s) per customer/service │
 Uptime Robot check ─ webhook ─┼──► │      │  (fan-out via ServiceDependency)       │
 Status page update ─ email/hook ┤  │      ▼                                        │
 Customer / supplier ─ email ───┘   │  diagnostics: our Sumo / Prometheus queries   │
 Operator ─────────── UI / wt ────► │      ▼                                        │
                                    │  outcome (below)                              │
                                    └──────────────────────────────────────────────┘
```

## Outcomes

Every assessment ends in one of these. A scenario is only fully specified once its expected
outcome is named.

| Outcome | What it means | What people see |
|---|---|---|
| **Closed · no issue** | Evidence shows no customer impact. | History only. With a policy, this happens automatically (`auto_close_no_issue`). |
| **Monitoring** | Inconclusive, or the supplier is still unstable. | Assessment stays open; nobody is paged for an incident. Monitoring cases recheck on a timer (ADR-061). |
| **Promoted → incident** | Impact confirmed. The incident clock starts at promotion (ADR-054). | Tier T1 is paged (or T2 when the policy routes there), and the SLA timer runs. |
| **Communication** | Customers or stakeholders need to hear about it. | A draft enters the review window, then is sent or suppressed (ADR-055). |
| **Specialist engaged** | Subject knowledge is needed, not more authority. | The specialist is paged; the tier and the clock are unchanged (ADR-052). |
| **Direct incident** | The source is trusted enough to skip assessment. | `/api/intake/webhook` creates the incident immediately. Use sparingly. |

## Signal catalog

| Source | Arrives via | Watch endpoint today | Identity (dedupe) | Scope it carries | Status |
|---|---|---|---|---|---|
| **Sumo Logic monitor** (our logs/metrics) | Outbound webhook; the payload is templated in Sumo | `POST /api/signals/sumo` (a playbook's first step, ADR-073), or `POST /api/signals/intake` | Sumo alert id | service (+ customer if the query is scoped) | Works: the Sumo endpoint acks at once with the page group (ADR-073). |
| **Prometheus / Grafana alert** (Watchtower) | Alertmanager or Grafana webhook | `POST /api/signals/alertmanager` | alert fingerprint | service | Works (ADR-065 adapter). |
| **Synthetic check on our endpoints** | Uptime Robot (or similar) webhook | `POST /api/signals/intake` | monitor id + down-event time | service | Works if the vendor can template the body and send our secret header. |
| **Synthetic check on a supplier** (e.g. Square API) | Uptime Robot webhook | `POST /api/signals/intake` with `supplier=Square` | monitor id + down-event time | supplier → fans out | Works. Fan-out needs `ServiceDependency` rows. |
| **Supplier status page** (Square, GitHub) | The status page's webhook or email subscription | `POST /api/signals/statuspage/<token>` (webhook) or email-in | incident id from the status page | supplier → fans out | Works: the Statuspage adapter (ADR-065), or email-in. |
| **Email from a person** (customer, supplier, colleague) | Today an address hosted by ServiceNow; SES on a subdomain later (#72) | `POST /api/email/inbound` (raw message) | `Message-ID` | `EmailRoute`: sender address or domain → customer/service/supplier | Parser works locally (`wt email-in`); the SES transport is still to come. |
| **Reply to a Watch email** | email | `POST /api/email/inbound` | `In-Reply-To` / `References` / `[CASE-0000-0025]` token | the existing assessment | Works locally. |
| **Operator by hand** | UI or `wt new` | `POST /api/cases/` | generated | whatever they enter | Works. |
| **Public status-page report** | Anonymous form (ADR-027) | `/api/report/incident` | rate-limited | none | Works. |
| **Session check** | Webhook (ADR-022) | `/api/checks/webhook` | check id | user session | Works. |

A signal for Watch's own intake has this shape (`/api/signals/intake`, shared-secret header):

```json
{"title": "Square payments API failing", "source": "uptimerobot",
 "signal": "Monitor 'Square /v2/payments' down: HTTP 503 from 3 regions",
 "supplier": "Square", "customer": "", "service": "",
 "source_event_id": "ur-778812-2026-11-16T14:02Z", "payload": {"...": "raw vendor body"}}
```

Anything that can template a webhook body sends this directly. Anything that can't gets a thin
adapter that translates its native body into this shape.

## Worked scenarios: Square as a payments supplier

Setup: `ServiceDependency` rows say that customers A and B use our **checkout** service, which
depends on **Square**. An active policy for checkout runs the diagnostic check
*"checkout payment error rate"* (a Sumo query on our own logs).

**1. Square's status page reports degraded payments; we're fine.**
The status page update arrives with `supplier=Square`. It fans out to assessments for
A/checkout and B/checkout. Each runs our payment error-rate query, which stays within bounds.
→ **Monitoring** while Square's incident stays open (recheck), then **closed · no issue** once it
resolves. Nobody is paged for an incident. The history shows we looked and why we concluded there
was no impact.

**2. Square's status page is silent, but our synthetic check on Square's API fails.**
Same fan-out, so the same path as scenario 1. If our error rate is up → **promoted** for each
affected customer, T1 paged, and the customer communication drafted with a review window. The
payments specialist area is engaged if T1 needs Square expertise.

**3. Our own Sumo alert fires: checkout 5xx at 4%. No supplier signal.**
One assessment, checkout scoped. The diagnostics confirm it → **promoted**. Twenty minutes later
Square posts an incident. *Expected:* it attaches as evidence to the open checkout assessment,
pointing at the likely root cause. *Now:* it attaches as `related_signal` evidence, and Square's later
recovery finds the same assessment (ADR-060). If Square's notice cites its status page, a
screenshot is filed as evidence, because the page itself has no timestamped permalink.

**4. A synthetic check blips once and recovers within a minute.**
A down webhook, then an up webhook. *Expected:* the down signal's diagnostics find no sustained
impact → **closed · no issue**, with the recovery recorded as evidence. *Now:* the up webhook
attaches to it as `signal_resolved` when both carry the same correlation key (ADR-059).

**5. A customer emails "card payments failing since 9:40".**
*Expected:* email-in maps the sender's domain to customer A and opens an A/checkout assessment
with the email body as the signal and attachments as evidence. Our acknowledgement goes out from
Watch with a `[CASE-…]` token. When the customer replies, the reply lands in the same assessment's
history rather than opening a new one.

**6. Square emails planned maintenance next Tuesday.**
*Expected:* an informational signal. It shouldn't page anyone or need an assessment closed by
hand. *Now:* a maintenance window (`wt maintenance add --supplier Square ...`) annotates signals in scope and
holds automatic promotion until it ends (ADR-064). Entering the window from the email is still by hand.

**7. Uptime Robot itself goes quiet** (expired subscription, broken webhook).
*Expected:* the absence of check-ins is visible. This mirrors the operations heartbeat Watch already
keeps for its own worker. *Now:* sources watched for silence call a heartbeat URL; silence past their limit
opens an assessment (ADR-062).

## Decisions

### D1 — Synthetic monitoring lives outside Watch. **Accepted: ADR-057.**
Uptime Robot, Checkly, Grafana synthetic monitoring and others already run continuous checks
cheaply, from many regions, with their own reliability. Watch's job is to **receive and assess**,
not to **probe**: a prober inside Watch fails exactly when Watch's own infrastructure is in
trouble (the ADR-002 argument). Prove it with an inexpensive Uptime Robot plan sending webhooks
to `signals/intake`.

What Watch *does* keep is **on-demand verification**: diagnostics run while assessing (today Sumo,
Prometheus and fixtures). A small `http` diagnostic provider would let an assessment ask "is
Square's API answering right now?" once, in context. That covers the "runner inside our project"
convenience without becoming a scheduler.

To verify before building: whether Uptime Robot's webhook can template a JSON body and set a
custom header for our secret. If it can't, we need an adapter, or a token in the URL as a weaker
fallback.

### D2 — Email in. **Accepted: ADR-058 (SES on a subdomain).**
Build the **parser** independently of the **transport**: raw RFC 822 message in, then a signal,
a reply on an existing assessment, or ignored. That part is the same whichever transport we pick,
and it can be developed and tested locally (`wt email-in message.eml`).

What the parser has to handle:
- **Sender → scope:** a table of domains/addresses → customer or supplier (like `ServiceDependency`).
  Unknown senders still create an assessment, just unscoped.
- **Threading:** `In-Reply-To`/`References`, or a `[CASE-0000-0025]` token in the subject, append the
  message to the existing assessment instead of opening a new one.
- **Dedupe:** `Message-ID` is the `source_event_id`.
- **Attachments** become evidence, under the existing upload limits.
- **Loops and noise:** ignore `Auto-Submitted`, bounces and out-of-office replies, and our own
  outbound messages.
- **Trust:** keep the SPF/DKIM/DMARC verdict on the assessment. A spoofed "customer" email should
  look different from a real one.

Transport options (pick by whichever approval is easier at work):
1. **AWS SES inbound on a subdomain** (`watch.example.com`): an MX record, then SES receipt rule →
   S3 (raw copy kept) → Lambda → `signals/intake`. Lives in `platform` as Terraform. Needs an IT DNS
   change for the subdomain only; the main domain and the ServiceNow address are untouched.
2. **A Google Workspace mailbox read by the Gmail API**: no DNS change, but needs a service
   account with Workspace admin approval (domain-wide delegation), plus push (Pub/Sub) or polling.
3. **An inbound-parse service** (Postmark, SendGrid, Mailgun): they POST parsed JSON to a webhook.
   Quickest to stand up, but adds another vendor for customer email.

**Chosen:** SES inbound on a subdomain (option 1). Gmail API access needs domain-wide delegation, a broader grant than Watch should hold. It's AWS-native, managed as Terraform,
keeps a raw copy for audit, and pairs with SES for sending. During the move off ServiceNow, have
the existing ServiceNow address also forward a copy to the Watch address, so both systems see
every message until we cut over.

### D3 — Email out. **Accepted: ADR-058 (SES).**
Today every communication goes to the local outbox (ADR-055). Put one transport interface behind
it: `local` (today) and one real transport. Recommend **SES** with the same subdomain as D2, so
that:
- `Reply-To` routes replies back to Watch, and `Message-ID`/`References` thread them (D2);
- sending reputation is isolated from the company's main mail;
- delivery events (bounces, complaints) come back via SNS and land in the communication's history.

SES starts in sandbox mode and needs a production-access request, a `cloud`-labelled dependency.
The alternative is the Gmail API sending as a Workspace user. Choose it only if work requires mail
to come from Workspace.

## Gaps this catalog exposes

1. **Recovery correlation** (#64): done in ADR-059. A `resolved` signal with the same correlation key
   attaches to the open assessment and rechecks it (scenario 4).
2. **Cross-signal correlation** (#65): done in ADR-060. A signal for a customer/service already being
   assessed is evidence on that assessment, and cited status pages are screenshotted (scenario 3).
3. **Maintenance windows** (#66): done in ADR-064. Signals in scope are annotated and automatic
   promotion is held until the window ends (scenario 6).
4. **Email in / email out:** the parser (#71, local) and the SES transport (#72, `cloud`).
5. **Vendor adapters** (#69): done in ADR-065 (Uptime Robot, Alertmanager/Grafana, Statuspage; Sumo
   uses a template). Statuspage's scheduled maintenance also creates maintenance windows.
6. **Monitor silence** (#68): done in ADR-062. Watched sources call a heartbeat URL; silence opens an
   assessment (scenario 7).
7. **`http` diagnostic provider** (#70): done in ADR-063.
8. **Monitoring rechecks** (#67): done. A recovery signal triggers a recheck (ADR-059), and policies
   recheck monitoring assessments on a timer (ADR-061, default every 30 minutes).

All the local gaps are done. The SES transport and
provider accounts are `cloud` work.
