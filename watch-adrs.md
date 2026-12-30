# Watch — Architecture Decision Records

> One ADR per decision we reasoned through, with the tradeoff each one accepts. Format: Context → Decision → Consequences (including what we give up). These exist so a reviewer — or future-you — sees the *why*, not just the *what*.

---

## ADR-001 — Step Functions (not an in-Django scheduler) for escalation timing
**Status:** Accepted

**Context.** Tiered escalation is time-based: an incident must move T1→T2→T3 on SLA deadlines, and we must be able to *prove* the handoff happened on time. The obvious option is a DB-backed scheduler (Celery Beat / APScheduler) — everything in Django, easy for permanent staff to own. Its flaw (multiple Fargate tasks → multiple loops → races) is real but solvable with `select_for_update` + idempotent transitions. So the deciding question was *not* "can we fix the race" — it was "is the escalation timeline core domain value that deserves durable, inspectable infrastructure?"

**Decision.** Model escalation as **one Step Functions Standard execution per incident**, with `waitForTaskToken`+timeout states per tier. **Python Lambdas make the decisions; Step Functions owns orchestration and timing.** Django remains system-of-record.

**Assumed volume (#6).** This is sized for **< 100 incidents/day**, human-paced — low-priority research/investigation tasks, not a high-frequency alarm stream. That implies a handful of state transitions per execution and few concurrent open executions. Standard workflows' 25k-event history ceiling is therefore non-binding, and per-transition billing is negligible at this rate. **At machine-generated or high-frequency volume, one-execution-per-incident would be the wrong primitive and this ADR must be revisited.**

**Consequences.**
- *Gain:* the timer **cannot silently fail** — it's held by AWS, survives any task death, and a missed escalation surfaces as a *failed execution → alarm*. Escalation reliability moves from best-effort to provable. Each execution is visually inspectable (strong audit story).
- *Gain:* the pattern transfers directly to deadline-driven case routing (e.g. benefits turnaround SLAs) — same primitive.
- *Cost:* a second mental model (ASL alongside Python) and a **clunkier local loop** (Step Functions Local). Accepted *specifically because* escalation timing is the heart of this product — this would not be worth it for a generic CRUD app.
- *Guardrail:* business logic stays in readable Python Lambdas; ASL holds only orchestration. Transitions remain idempotent (Step Functions retries must be no-ops when already applied).

---

## ADR-002 — Durable, decoupled intake (webhook → queue → app)
**Status:** Accepted

**Context.** This is an incident tool. The moment it's most needed is often when infrastructure is degraded — i.e. when its own app tier may be impaired. An intake path that requires Django+RDS to be healthy will drop incidents exactly when they matter most.

**Decision.** `Alerting-platform webhook (any sender — ADR-049) → API Gateway → SQS → idempotent consumer → Incident`. **Acknowledge on enqueue, not on processing.**

**Consequences.**
- *Gain:* an incident is captured the instant it hits SQS (multi-AZ by default), even if the worker tier is mid-failover; processing catches up on recovery. The source never blocks on our database.
- *Cost:* eventual-consistency between "captured" and "visible as a worked incident" — acceptable and expected for intake.
- *Guardrail:* consumer dedupes on a source key / payload hash so retried deliveries don't double-create.

---

## ADR-003 — Managed feature flags (AppConfig), not a homegrown Django flag app
**Status:** Accepted

**Context.** A tempting idea: build a Django app to manage flags so local and cloud behave identically. The instinct (one mechanism everywhere) is right; the implementation is a trap.

**Decision.** Use **AWS AppConfig** via the **AppConfig Agent** (ECS sidecar in prod, container locally), behind a thin `flags.is_enabled()` seam. Unit tests use an in-memory stub.

**Consequences.**
- *Why not homegrown:* we'd be rebuilding a managed service (caching, propagation, rollback, an evaluation API) and — worse — flag-change audit would land in *application data* instead of the AWS audit boundary we deliberately standardized on (see ADR-004). It also becomes permanent in-house infrastructure and a bus-factor risk on a contract handed to permanent staff.
- *Parity is already solved:* the Agent gives an identical `localhost:2772` path locally and in Fargate. The only "difference" is the in-memory stub at the **unit-test** boundary — which is just "tests stub their dependencies," not a parity violation.
- *Principle:* prefer the managed service behind a thin interface over a homegrown version of it. The seam buys swappability for one class.
- *Cost:* poll-based propagation (~45s) — never design for sub-second flips.
- *Guardrail (watch#57):* **every runtime that evaluates a flag must reach `localhost:2772`.** The escalation Lambdas run `incidents.services`, so they carry the **AWS AppConfig Lambda extension layer** (same port, same profile, same `appconfig_read` policy as the ECS sidecar) — not `FLAGS_PROVIDER=memory`, which silently pinned every Lambda-evaluated flag to its default (`paging_enabled` was dark for auto-escalations). A new runtime that imports `services` gets the extension or the sidecar, never a stub.

---

## ADR-004 — GitHub validates, AWS adjudicates (CI/CD audit lives in AWS)
**Status:** Accepted

**Context.** The target environment does **not** have GitHub Enterprise, so GitHub's audit log is not a system-of-record we can rely on. CI/CD evidence ("which gate passed, who shipped, what shipped") must live where durable audit exists — AWS.

**Decision.** GitHub hosts repos and runs **lint/format only** (mirroring local pre-commit hooks, non-authoritative). The **authoritative** test/build/scan/deploy runs in **CodePipeline/CodeBuild/CodeDeploy**, captured in CloudTrail + pipeline/deploy history. CodeBuild reports commit status back to GitHub for developer visibility.

**Consequences.**
- *Gain:* binding gates can't be bypassed on the GitHub side; the audit trail is in AWS, consistent with the rest of the system. Closes the "local hooks can be skipped" gap — the GitHub check is a convenience mirror of a gate enforced authoritatively downstream.
- *Cost:* devs get authoritative pass/fail in CodePipeline, not natively in the PR UI; mitigated by status-back so they still see green/red in GitHub.

---

## ADR-005 — Single-region Multi-AZ + honest degradation (defer multi-region)
**Status:** Accepted

**Context.** CloudFront keeps the static SPA alive during a regional outage — but "alive but can't accept or escalate an incident" is arguably worse than honestly down, because people trust it when it's lying. True regional resilience (Aurora Global, active-passive, Route 53 failover) is a real, heavy project.

**Decision.** v1 targets **single-region, Multi-AZ** survival (RDS Multi-AZ, Fargate across AZs, SQS/ALB already multi-AZ) **+ durable decoupled intake (ADR-002) + honest degradation** in the SPA. Leave seams clean for multi-region; do not build it now.

**Consequences.**
- *Gain:* AZ-failure survival nearly for free; intake durability hardened independently; the SPA tells the truth about its own state and points users at their team's documented fallback when degraded (ADR-049: no named external system).
- *Cost:* a full regional outage degrades the worked-incident experience (intake still captures). Accepted for v1.
- *Guardrail:* don't let the "CloudFront stays up" fact lull anyone into claiming regional resilience the backend doesn't have. State the availability target explicitly.

---

## ADR-006 — Terraform/Terragrunt over CDK
**Status:** Accepted

**Context.** The estate isn't AWS-only — Cloudflare, the GitHub org, and SaaS need managing in the same IaC idiom. CDK is AWS-only.

**Decision.** **Terragrunt** with separate stacks. Default toward AWS-native services elsewhere, but IaC is the deliberate exception because the estate spans providers and a declarative `plan` diff is itself an audit artifact.

**Consequences.**
- *Gain:* one idiom across all providers; human-readable plan diffs for change control / audit.
- *Cost / tension:* slightly against the "prefer AWS-native when comparable" default — pre-empted by naming IaC as the intentional exception.

---

## ADR-007 — Incident lifecycle: orthogonal `status` × `tier`, ack doesn't stop the clock, one task token per tier
**Status:** Accepted
*(Amended by ADR-069: `Case.stage` replaces `status`, the fields live on `Case`, `engine_status` is derived; and by ADR-070: tier limits come from the timer catalog.)*

**Context.** Spec review surfaced three coupled gaps (#1/#2/#3). The original model used a single linear enum (`NEW → TRIAGED_T1 → ESCALATED_T2 → ESCALATED_T3 → RESOLVED`), which (a) conflated *tier* with *lifecycle* — implying resolution only follows T3, when most incidents resolve at T1/T2; (b) carried a `TRIAGED_T1` state with no T2/T3 equivalent (asymmetric); (c) left the `waitForTaskToken` token absent from the domain model, so the manual-escalation path had nothing to call `SendTaskSuccess` with; and (d) never said what resolution does to a still-parked execution — a resolved incident could later auto-escalate via timeout (zombie timer). Underneath all four sits one question: *what ends a tier's wait, and what merely annotates it?*

**Decision.**
1. **State is two orthogonal fields:** `status ∈ {OPEN, RESOLVED}` and `current_tier ∈ {T1, T2, T3}`, plus `acknowledged_at` (nullable). The old enum maps as `NEW = (OPEN, T1, ack=null)`, `TRIAGED_T1 = (OPEN, T1, ack=set)`. Resolution is legal from **any** tier.
2. **One tier = one `waitForTaskToken`** with `timeout` = that tier's SLA. The token is consumed **exactly once per tier**, by a tier-ending decision.
3. **Acknowledge does not stop the clock.** ACK is a Postgres event + audit record; it does **not** consume the token. An acked-but-unresolved incident still auto-escalates at its SLA deadline — acknowledging is not progress.
4. **Three tier-ending outcomes, one path.** ESCALATE and RESOLVE call `SendTaskSuccess` with an `outcome` field routed by an ASL `Choice` (RESOLVE → `Succeed`; ESCALATE → next tier); a timeout is caught and auto-escalates with `actor=system:auto-escalation`. Resolution terminates via `Succeed`, **not** `StopExecution`, so the execution history stays a clean, inspectable record.
5. **One outstanding token ⇒ one field.** `current_task_token` lives on Incident, written **atomically** by the tier-entering Lambda alongside `current_tier` + `sla_deadline_at`, and nulled on consume. The API **never trusts a client-supplied token**: it looks up the current one, rejects if `current_tier` moved from the client's expected tier (optimistic concurrency), and treats `SendTaskSuccess` on an already-consumed token (`TaskDoesNotExist`) as an idempotent no-op.

**Consequences.**
- *Gain:* resolve-from-any-tier is natural; the audit record carries both dimensions; the T1-only "triaged" asymmetry is gone. One token, one wait per tier — the simplest ASL that works.
- *Gain:* "ack doesn't stop the clock" keeps the core promise intact — **absence of resolution stays alarmable** (consistent with ADR-001), and the unified manual/automatic path holds because every tier-ending action goes through the same token.
- *Gain:* no zombie timers — RESOLVE consumes the token and ends the execution in `Succeed`.
- *Cost:* ACK has no protective effect — a tier whose SLA is set too short will auto-escalate even while actively worked. Mitigated by setting tier SLAs to realistic working windows; **per-incident SLA extension is deferred** as a later explicit feature, not v1.
- *Cost:* a single token field keeps no in-tier token history — acceptable, since a tier issues exactly one token and the `transitions[]` log already provides per-tier audit.
- *Guardrail:* token consumption is idempotent; concurrency races are resolved by the expected-tier check plus treating consumed-token errors as no-ops. Transitions remain idempotent (ADR-001).

---

## ADR-008 — Authentication & authorization: Django session auth, tier-role-or-above, separate webhook auth
**Status:** Accepted · *amended: rolling multi-day session lifetime*

**Context.** Spec review (#5) found auth unspecified: §4.3 externalizes sessions to Valkey and §3 names T1/T2/T3 roles, but no authentication mechanism was stated and no rule said *who* may advance or resolve an incident — i.e. nothing guarded the `SendTaskSuccess` call introduced in ADR-007. Two sub-problems: human auth (which must cohere with the existing Valkey *session-cookie* decision — a stateless JWT model would moot it), and machine intake auth (the webhook), plus the authorization rule itself. ADR-003's "prefer a managed service over homegrown" instinct points at Cognito, but Django's session auth is a framework feature, not a reimplemented managed service, and it's the option coherent with §4.3.

**Decision.**
1. **Human authentication = Django's built-in session auth**, server-side session cookies in **Valkey** (consistent with §4.3 and the stateless-task requirement). Tiers are **Django Groups** (T1/T2/T3). **SSO/OIDC federation is left as a clean seam** (pluggable Django auth backend), not built in v1.
2. **Authorization rule for tier-ending actions** (ACK / ESCALATE / RESOLVE): a user may act **iff they hold the incident's `current_tier` role or any higher tier** (senior override). Role-based, **not** per-assignee (v1 keeps assignment simple, §3). This is the guard in front of the `SendTaskSuccess` path from ADR-007.
3. **Intake/webhook auth is machine-to-machine and fully separate** from human sessions: **API Gateway** authorizes the intake webhook via a shared secret / request signature (or IAM), validated **before** SQS enqueue. The human path and intake path share no credentials.
4. **Session lifetime is long and rolling** (amended 2026-07-06): `SESSION_COOKIE_AGE` = **14 days** (env-tunable) with **`SESSION_SAVE_EVERY_REQUEST`** so the Valkey TTL slides forward on every request — an *active* user is never logged out; only ~14 days of **inactivity** expires the session. Django's "refresh token" analogue for a session-cookie model (there are no JWTs to refresh). Persistent cookie (survives browser close); `SESSION_COOKIE_SECURE` in prod. Rejected a short fixed expiry (the default counts from login and ignores activity → surprise logouts mid-work).

**Consequences.**
- *Gain:* coherent with the existing Valkey session decision — no rework of §4.3; trivial for the local/phone loop; no external IdP dependency for v1.
- *Gain:* the tier role is a real **access boundary**, so "who was allowed to hand off" is enforced and auditable — the `actor` on each `Transition` is an authenticated, authorized user, reinforcing the core audit story (ADR-001).
- *Gain:* senior override ("or above") matches real ops without per-assignee complexity.
- *Cost:* **no SSO in v1** — users carry app-local credentials, real identity-duplication friction for a day-job tool; accepted, with the OIDC backend seam as the upgrade path (consistent with ADR-005's "leave seams clean").
- *Cost:* "or above" lets a higher tier act on a lower-tier incident the assigned tier hasn't yet seen — intentional (override), so tier is a floor, not an exclusive lock.
- *Guardrail:* the authz check sits at the API boundary in front of `SendTaskSuccess`; combined with ADR-007's expected-tier/optimistic-concurrency check, an authorized-but-stale action is still rejected. The webhook secret is handled per §4.3 (Secrets Manager / SSM), not inline.
- *Session-theft note (2026-07-06):* the fixed-vs-rolling **expiry anchor is a negligible difference** for a stolen cookie — the harm is immediate, so what matters is the 14-day *tail*, not where it starts. Actual mitigations are **theft prevention** (`HttpOnly` + `SameSite=Lax` — Django defaults; `Secure` in prod) and **instant revocation**: server-side sessions in Valkey can be killed on demand (delete the key / flush a user's sessions) — the lever a stateless JWT wouldn't give. So rolling sessions are a UX win with no meaningful added exposure. **Revocation is now wired** (a `UserSession` reverse index — the cache backend has no user→sessions lookup): a self-service **"sign out everywhere"** in `/ui/settings` (revokes the user's other sessions, keeps the current device) and a Django-admin **force sign-out** action for superusers.

---

## ADR-009 — Intake idempotency: source-id-first key, dedupe scoped to the open incident
**Status:** Accepted · *Refines ADR-002*
*(Amended by ADR-069 §7: the partial index is on open stages.)*

**Context.** ADR-002 required an idempotent consumer that "dedupes on a source key / payload hash," but spec review (#4) found that under-specified: a source key and a payload hash are **not** equivalent, and neither alone handles both retried deliveries *and* legitimate recurrences. A pure content hash conflates "the same alert fired again next week" with "this delivery was retried"; requiring a source id outright is brittle if a source can't emit one.

**Decision.**
1. **Dedupe key** = the source-provided event/delivery id when present, **else** `sha256` over a **normalized** payload (volatile fields — firing timestamp, delivery/sequence ids — stripped before hashing; the exact strip-list is per-source config).
2. **Dedupe is scoped to the open incident:** a partial unique constraint `UNIQUE(dedupe_key) WHERE stage IN (assessing, incident)` (amended by ADR-069 §7). The consumer creates via `INSERT … ON CONFLICT DO NOTHING`.
   - Retries/redeliveries while the incident is `OPEN` → idempotent no-op.
   - A re-fire **after** the incident is `RESOLVED` → a new incident (recurrence honored).
3. **Enforcement is in Postgres** (system-of-record), not the queue. SQS stays **standard** (not FIFO); FIFO content-dedup (5-min window, ordering/throughput constraints) is neither durable nor authoritative enough for this guarantee. The DB constraint also resolves the concurrent-consumer race.

**Consequences.**
- *Gain:* retried deliveries can't double-create (ADR-002's goal), and genuine recurrences after resolution still raise a fresh incident — both behaviors fall out of one partial index tied to the ADR-007 `status` field.
- *Gain:* precise dedupe for sources that emit a real event id; a safe fallback for those that don't, without rejecting deliveries.
- *Cost:* while an incident is `OPEN`, a *legitimately distinct* event that happens to normalize to the same key (no source id, identical content) is absorbed into the open incident rather than raised separately — accepted; it surfaces as repeat deliveries on the existing incident, and a real source id avoids it.
- *Cost:* per-source normalization (which fields are volatile) is config that must be maintained as sources are added — a small ongoing tax, localized to intake.
- *Guardrail:* the unique index is the authority; the consumer's `ON CONFLICT DO NOTHING` must be a true no-op (no partial side effects before the insert), keeping intake idempotent under retry and concurrency (consistent with ADR-001/002).

---

## ADR-010 — Local realization of the escalation engine: commit-Lambda-as-sole-writer + host shim
**Status:** Accepted · *Realizes ADR-001/007*

**Context.** ADR-001/007 put escalation in Step Functions with Python Lambdas deciding. Making the engine *actually run* locally (not the `LOCAL_MODE` shortcut where the API calls `services` directly) raised two questions: (a) **who writes the Transition** when a human escalates — the API or a Lambda — and how the actor reaches the writer; and (b) **how Lambdas run locally** with DB access when this sandbox can't build Lambda images (no PyPI/registry egress at build time). A naïve "API writes the transition *and* SendTaskSuccess advances the ASL, which re-tokenizes" double-writes and races the Lambda.

**Decision.**
1. **The commit Lambda is the sole writer of Transitions when the real engine runs.** The API only `SendTaskSuccess({outcome, actor})`; the acting user flows through the task output (`$.decision.actor`), and timeouts commit with `actor=system:auto-escalation`. One ASL graph: each tier `waitForTaskToken` (`record_token` persists token+SLA) → `Choice` → a `commit` task that calls the shared idempotent `incidents.services.escalate/resolve`. Removes the API-vs-Lambda race; matches the spec's "Lambdas decide and write back".
2. **Lambdas run on the host behind a tiny Lambda-Invoke shim** (`incidents/lambda_shim.py`, `run_lambda_shim`) that Step Functions Local reaches via `LAMBDA_ENDPOINT=http://host.docker.internal:9050`. Handlers `django.setup()` and call the same `services` the API uses — one decision implementation, two callers (ADR-001 guardrail).
3. **`ESCALATION_LOCAL_MODE` keeps the direct-`services` path** so hermetic unit tests and a no-SFN dev loop work without the engine; the real path is integration-tested (Step Functions Local + shim + real Postgres).

**Consequences.**
- *Gain:* the real **timeout → auto-escalate → Transition(system)** and human SendTaskSuccess round-trips run against AWS's own engine locally — the core domain value, proven by `test_escalation_e2e.py`. ASL routing is separately covered by mocked Step Functions Local tests and a hermetic structural test.
- *Gain:* manual and automatic transitions are identical in shape and idempotent; SFN retries and the LOCAL_MODE/real overlap are safe.
- *Cost:* the host shim is a local-only stand-in for deployed Lambdas (prod packages the same handlers via the Terragrunt escalation stack). It speaks just enough of the Lambda Invoke API — notably **chunked** request bodies and the function-error header.
- *Cost:* two code paths (LOCAL_MODE direct-call vs real engine). Accepted: LOCAL_MODE keeps units hermetic and the phone-first loop simple.
- *Guardrail:* each tier wait sets `ResultPath` so the task output never clobbers `caseId`; transitions stay idempotent (ADR-001).

---

## ADR-011 — Server-rendered working surface (Django + HTMX) + React status page
**Status:** Accepted · *Refines §4.4*
*(Amended by ADR-072: compiled Tailwind with no CDN, a plain-HTML status page, one case page; and by ADR-021/069: `Comment` became `CaseEvent`.)*

**Context.** §4.4 specified a single React SPA on S3+CloudFront as *the* frontend. But two needs are distinct: (a) the **internal working surface** where investigators view / comment / ack / escalate / resolve — high-interaction, auth-gated, tightly coupled to the Django domain and its tier authz; and (b) a **public, at-a-glance status page**. Building (a) as an SPA duplicates the domain + authz across a JSON API and a client, and adds a JS build/deploy pipeline for what is mostly server-driven forms over existing models.

**Decision.**
1. **The working surface is server-rendered Django templates + HTMX + Alpine.js + Tailwind** (`/ui/...`). Mutating actions reuse the **same `incidents.services` decision functions and tier-or-above permissions as the API**; HTMX swaps one `#incident-body` partial. Assets load via **CDN (zero build)** for v1; prod compiles Tailwind to a fingerprinted bundle in CodeBuild (§4.6).
2. **The React SPA (S3+CloudFront) narrows to a status page** (system health + incident posture), keeping the honest-degradation story (ADR-005). Read-only; need not share the working surface's session auth.
3. **Added a `Comment` model** (flat: author, body, timestamp), rendered in the incident timeline next to Transitions. Internal-only (responder notes; not synced anywhere — ADR-049).

**Consequences.**
- *Gain:* one implementation of incident state + authz drives **both** the API and the UI — no duplicated domain logic in a client. The working surface ships without a JS build step and is fast to extend.
- *Gain:* clear separation of concerns — interactive internal work (Django/HTMX) vs public read-only status (React SPA).
- *Cost:* two frontend idioms instead of one. Accepted: each fits its job, and the SPA shrinks to a thin read-only surface.
- *Cost:* Tailwind via CDN isn't production-grade (no purge/fingerprint). Mitigated by the documented prod path (compile in CodeBuild, §4.6).
- *Guardrail:* UI actions go through the same idempotent services + permission checks as the API (ADR-001/008); no business logic in templates. New UI code is held to the same coverage + Sonar gates.

---

## ADR-012 — On-call schedule overlays tier Groups (capability vs. responsibility)
**Status:** Accepted · *Refines ADR-008 / §3* · *Amended by ADR-066 §7: in deployed environments the schedule is owned by Grafana IRM and `OnCallShift` is a read-only copy synced from it; capability vs. responsibility is unchanged.*

**Context.** Tiers are static Django Groups granting who *may* act (ADR-008, tier-or-above). Real escalation also needs to know who is **on-call** for each tier right now — to auto-assign and to page (ADR-013). Making the schedule the source of authz would couple "can act" to the rota: a scheduling gap would leave a live incident with **nobody authorized**, and it loses senior-override / coverage.

**Decision.** Add an on-call schedule that **overlays** the Groups; it does **not** change authz.
- **Groups remain capability/authz** (tier-or-above, ADR-008), unchanged.
- An **`OnCallShift`** (tier, user, starts_at, ends_at) defines **responsibility**. `current_on_call(tier, at=now)` resolves the active shift (most recent if overlapping; `None` on a gap).
- On entering/escalating to a tier, the engine sets `incident.assignee = current_on_call(tier)` — realizing §3's "auto-route on escalation" and giving the unused `assignee` field meaning. A gap leaves `assignee` null; the incident stays actionable by any T-or-above member.
- v1: explicit shifts (admin + a small HTMX schedule view). Recurring-rotation generation is later.

**Consequences.**
- *Gain:* who-can-act and who's-on-call are orthogonal — a rota gap degrades to "anyone in the tier can act," never "no one can." Senior override preserved.
- *Gain:* `assignee` becomes real, giving paging a target (ADR-013).
- *Cost:* two concepts (membership + schedule) to manage — accepted; they answer different questions.
- *Guardrail:* assignment is **advisory** (who *should* take it); authz is still the gate on every action (ADR-008). Assigning grants no authority.

---

## ADR-013 — Escalation paging via ntfy, targeted at the on-call
**Status:** Accepted · *amended: unguessable topic names (secret salt)* · *Amended by ADR-066: deployed environments deliver pages through Grafana IRM; ntfy stays the local provider.*

**Context.** Escalation moves the tier silently — no human is notified. We need to page the responsible person when an incident reaches their tier (manual or auto). ntfy.sh is a lightweight pub-sub push service (HTTP POST to a topic; phone/web subscribers) that fits the phone-first loop.

**Decision.**
- On a **real tier change** (new incident at T1, or escalate to T2/T3 — **not** on ACK), **page the current on-call** (ADR-012) via ntfy: POST to the on-call's per-user topic `watch-<env>-user-<id>`; **fall back** to the tier topic `watch-<env>-tier-<T>` when the rota has a gap.
- **Topic names carry a secret salt so they can't be derived from the (public) source.** `NTFY_TOPIC_SECRET` (env locally, SSM in prod — like `NTFY_TOKEN`) is HMAC-SHA256'd with each target's identity into a 12-hex suffix: `watch-<env>-user-<id>-<hmac>` / `watch-<env>-tier-<T>-<hmac>`. Each topic is **independently** unguessable and the secret never appears in the string (leaking one topic doesn't expose the secret or any other). Empty secret → the plain topic (local default, back-compatible). `manage.py paging_topics` prints the current topics to subscribe to (the suffix isn't derivable without the secret); each logged-in user also self-serves **their own** topic (+ the tier fallback topics for their tier) on the `/ui` settings page — scoped to the requester, never other users'.
- **One hook in the single transition-writer** (`services`), so manual and auto escalation page through one path (ADR-001).
- **Behind a flag** `paging_enabled` (ADR-003); **best-effort**, with a notification **audit record** per attempt (sent/failed). Provider behind a thin `notify(...)` seam so ntfy can be swapped/self-hosted.

**Consequences.**
- *Gain:* humans actually get paged on time, targeted to the on-call, quiet, degrading to a tier broadcast on a gap.
- *Cost / caveat:* ntfy topics are **public by default** and pages can be sensitive — mitigated in depth: **unguessable topic names** (the `NTFY_TOPIC_SECRET` salt above) so subscribe/publish is closed to source-readers, plus **access tokens or a self-hosted ntfy** in prod. The seam keeps the server swap to one class.
- *Cost:* best-effort paging is not guaranteed delivery. Upgrade path: enqueue (SQS) → a notifier with retries, decoupled from the engine; the audit record makes misses visible.
- *Guardrail:* paging is **fire-and-forget after the transition commits** — it never blocks or alters the escalation decision, and a paging failure ≠ an escalation failure (the latter is still the alarmable "failed execution", ADR-001).

---

## ADR-014 — Rollout modes: generalize the flag seam (on/off/sample), env-var + AppConfig providers
**Status:** Accepted · *Refines ADR-003*
*(Built as `flags.active()` in `incidents/flags.py`.)*

**Context.** ADR-003 put a thin `flags.is_enabled(name, default)` seam in front of AppConfig so the provider is swappable. Two needs push past a boolean: (a) some controls want **always-on / always-off / random-sampling** — e.g. run AWS DevOps Agent on a *fraction* of incidents (`gotoplanb/platform#17`), or sample any expensive/experimental path; and (b) the right *storage* differs by case. A stable, reviewed per-environment posture ("always on for work") is better as an **env var set via Terraform** — a change is a PR + `plan` diff + redeploy, audited in the IaC (ADR-006/004) — while an occasional/on-demand toggle or a live-tuned sample rate ("occasionally in the personal project") wants **AppConfig**'s runtime flip (~45s, CloudTrail). So *env var vs feature flag is a **provider** choice behind the one seam, not an either/or.*

**Decision.**
1. **Generalize the seam to a rollout mode.** A control resolves to `on`, `off`, or `sample:<rate>` (0.0–1.0). The seam exposes `flags.active(name, key=None) -> bool`: `on`→True, `off`→False, `sample:R`→**deterministic** `hash(key) < R` (stable per entity — a given incident is consistently in or out), or random when no `key`. `flags.is_enabled(name, default)` stays as the on/off convenience wrapper.
2. **Pluggable providers, one value format** (`on|off|sample:0.1`): **env var** (static per-env via Terraform/ECS task def — the **default**; keeps config changes in the IaC audit trail), **AppConfig** (runtime toggle + live-tunable rate via the agent; identical `localhost:2772` path, ADR-003), **in-memory** (tests).
3. **Flag taxonomy.** **Release flags** are short-lived forks ("done" = both branches tested + a documented removal step, ADR-003). **Operational toggles / kill-switches** (`devops_agent.*`, `paging_enabled`) are **permanent** — kept indefinitely, both branches tested forever; the removal step does not apply.
4. **Implementation lands with the first consumer** (paging `gotoplanb/watch#8` or DevOps Agent #17), behind the existing `incidents/flags.py` seam, with both branches + the sampling boundary unit-tested (90% gate). Built ahead of a consumer = unused, so deferred.

**Consequences.**
- *Gain:* one reusable primitive covers always-on / always-off / sampled rollouts for anything (cost-gating an agent, sampling an experiment, rate-limiting), with storage chosen per case.
- *Gain:* "always on for work" = env var via Terraform (reviewed, IaC-audited, stable); "occasionally in personal" / live rate tuning = AppConfig (nimble). Each environment picks without app changes.
- *Gain:* deterministic sampling makes sampled behaviour debuggable and stable per entity.
- *Cost / nuance vs ADR-003:* env var becomes a first-class (default) provider, softening "prefer the managed service" — justified, since a Terraform-set env var is *more* reviewed/auditable than a runtime flip for stable posture; AppConfig stays for when runtime dynamism is the point.
- *Guardrail:* AppConfig propagation is poll-based (~45s) — never assume sub-second flips (ADR-003). Operational toggles are permanent — don't "clean them up."

---

## ADR-015 — Cost profiles: lean (public-subnet, no-NAT) default with a documented HA upgrade
**Status:** Accepted · *Refines ADR-005*

**Context.** ADR-005 targets single-region Multi-AZ survival (RDS Multi-AZ, private subnets behind NAT, Fargate across AZs). For the **personal deployment** that runs ~$220–280/mo across a persistent staging+prod — **NAT gateways (~$36/env)**, **Multi-AZ RDS** (~2× the instance), and **two always-on environments** dominate the bill. Goal: keep dev/personal use **< $100/mo** without throwing away the HA design.

**Decision.** Two **cost profiles**, selected by Terragrunt variables; **lean is the default for personal/dev**, **ha** is one flag-flip away and fully documented.
- **lean (default):** **public subnets + public-IP Fargate (no NAT gateway)**; one persistent **prod** env + **ephemeral staging** (spun up for a pipeline run, then `terragrunt destroy`); RDS **single-AZ** (Multi-AZ optional). ≈ **$60–90/mo**.
- **ha:** private subnets + **NAT gateway(s)**, RDS **Multi-AZ**, Fargate across AZs — the ADR-005 design — applied for occasional secure testing then torn down, or kept on when the workload warrants.
- The **network stack ships the toggle from day one** (e.g. `enable_nat` / `private_networking`, default `false`) so switching profiles is a *variable change, not a rewrite*. App subnet placement + `assign_public_ip` and RDS `multi_az` follow the profile.
- **The architecture docs say so explicitly:** "these are public subnets, chosen for cost and simplicity while developing; see *Extending to private subnets + NAT* for the secure profile" (`platform/ROLLOUT.md`).

**Consequences.**
- *Gain:* ~$60–90/mo personal/dev cost; the HA/secure profile is a documented, low-friction toggle for occasional testing — best of both worlds. Ephemeral staging means you pay for pre-prod only while a pipeline run needs it.
- *Cost / trade-off:* lean runs the app in **public subnets with public IPs** and (optionally) **single-AZ** RDS — a conscious reduction of isolation/survival vs ADR-005, accepted for personal/dev. **Not** the posture for the day-job production estate, where `ha` (private + Multi-AZ) applies.
- *Guardrail:* keep **both code paths exercised** — `tofu validate`/`plan` both profiles so the `ha` path never bit-rots. Security groups stay least-privilege regardless of subnet placement; secrets/state posture is unchanged.

---

## ADR-016 — Telemetry topology: the app is backend-agnostic; OTLP to a local Alloy collector, topology varies per environment
**Status:** Accepted · *Refines ADR-003* · *Amended 2026-11-20 by ADR-066: prod's vendor is **Sumo Logic**, with Grafana Cloud as an optional second destination.* · *Amended 2026-06-30: staging uses the sidecar+gateway topology too (mirrors prod, per ADR-019); the only per-env difference is the exporter destination; Watchtower runs in AWS as a platform slice (ADR-018), never the laptop.* · *Amended 2026-07-02: plane **deployed & verified end-to-end on staging** (app → local Alloy sidecar → per-env Alloy gateway → Tempo, viewed as live traces in Grafana). Realized as platform-repo modules `modules/{alloy,gateway,tempo,grafana}` — the shared Alloy renderer (`sidecar`/`gateway` roles) is the "shared config module" guardrail; the Watchtower slice is these modules (rewritten from the ~/watchtower draft), **co-located in the staging VPC and kept warm-minimal** (deviations → ADR-018/019). **Prod's gateway exports to Grafana Cloud** (managed vendor), confirming §2 — no Tempo/Watchtower in product prod. Tail-sampling (§3) is a gated var, currently off pending enablement.* · *Amended 2026-07-05: tail-sampling **enabled** on the staging gateway (Session Check, ADR-022, now queries the staging Tempo end-to-end — provider `tempo`, SG-scoped query access). Added the **`authenticated` keep policy** (§3): session-bearing traces (`session.id`) are kept 100% so a Session Check is never fooled by a session that was sampled away; only unauthenticated volume is sampled.*

**Context.** The application must **never know what telemetry backend exists, in any environment.** An app that names a vendor or a remote endpoint couples it to that backend's identity and availability, and forces a redeploy to switch. Earlier notes ("OTel → existing Watchtower") conflated a local dev convenience with a deployed topology and implied prod depends on Watchtower — it must not (ADR-018).

**Decision.**
1. **The app emits OTLP to a *local* Alloy collector — identical app config everywhere.** `OTEL_EXPORTER_OTLP_ENDPOINT` → localhost (a sidecar); `OTEL_RESOURCE_ATTRIBUTES=deployment.environment=<env>`; `service.version` = git SHA. **No vendor name, no exporter-type switch, in the app, ever.** *Where* telemetry goes is a **collector-config IaC artifact per environment**, never an app env var. Switching a backend (Datadog → Sumo) is a collector-config change, **no app redeploy**.
2. **Both deployed envs share the same topology; the Alloy *config* is shared.** Local = Alloy as a compose service → local Watchtower/debug, 100%. **Staging and prod both** = Alloy **sidecar per app task** + a **gateway collector**, **tail-based** sampling (keep all errors + slow; sample boring successes). We don't run many apps, so a shared per-env collector isn't worth diverging staging from prod (ADR-019). The **only per-env difference is the gateway's last hop:** staging → the **in-AWS Watchtower platform slice** (ADR-018); prod → **managed vendor** (Grafana Cloud / Datadog / Sumo). *(Originally staging used one shared lean Alloy; amended — staging mirrors prod.)*
3. **The prod gateway owns the three things you don't spray across tasks:** vendor **credentials** (Secrets Manager → gateway, not every task); **redaction/masking before egress** (centralized at the boundary — the masking floor of §4.8 raised to the telemetry layer); **tail-based sampling** (requires seeing the whole trace, which a per-instance sidecar can't — this alone justifies the gateway).
   - **The tail-sampling policy is incident-tuned (#23, implemented 2026-07-02).** A trace is kept if it matches **any** policy: `authenticated` (any span carrying `session.id` — a session-bearing trace; added 2026-07-05), `errors` (any ERROR span), `slow` (over the latency floor, default 1s), `writes` (`http.method` ∈ POST/PUT/PATCH/DELETE — every ack/escalate/resolve/intake, i.e. every state transition), else a `reads` probabilistic slice (default 10%) of the boring GETs (health, status, lists). Rationale: on an incident tool the state transitions and failures are exactly what you replay during a postmortem — they must **never** be sampled away — while health/status polling is high-volume and low-value. **`authenticated` keeps *every* session-bearing trace** because **Session Check (ADR-022) looks a session's traces up by `session.id`**: a session that was authenticated but all *successful GETs* could otherwise be sampled down to **nothing** — a misleading "clean" — and dropping the GETs around a real error leaves the session **un-reconstructable**. So sampling only ever touches **unauthenticated** volume (the keep attribute is `keep_authenticated_attribute`, default `session.id`; note the SSE status page (ADR-024) already removed the largest read-volume source — polling — so aggressive read-sampling matters less regardless). Enabled on **both** gateways (staging rehearses prod); staging verified 6/6 writes kept vs 4/50 reads (~8%), and **4/4 authenticated GET traces kept at 10% read sampling** (chance ≈ 0.4 → the `authenticated` policy is what retains them). Two caveats folded in: **tail-sampling requires each policy attribute on its own line in Alloy River** (compact one-liners fail to parse); and it's **traces-only**, so a **traces-only backend (Tempo) must drop metrics + logs at the gateway** (`dest_traces_only`) or they're rejected `Unimplemented`; a full LGTM/vendor (Grafana Cloud) takes all three.
4. **Sidecar everywhere in prod keeps egress off the app's critical path** — backend down ≠ app blocked; the sidecar buffers. The app never exports straight to a remote endpoint.
5. **Staging is a faithful prod rehearsal:** identical sidecar + gateway + processors/redaction/tail-sampling — only the gateway's exporter **last hop** differs (the **in-AWS Watchtower platform slice**, not the laptop). The one thing this can't cover — the **vendor-specific export** (auth, ingestion quirks, dashboards) — is validated in a vendor free-tier project; Watchtower can't stand in for it anyway.

**Consequences.**
- *Gain:* swap a backend = collector change, no redeploy; egress off the critical path; creds/redaction/tail-sampling centralized at one boundary; "the app knows nothing about its environment" enforced.
- *Cost:* both envs run a sidecar per task (small overhead) **plus** a gateway — consistent shape, fidelity over micro-optimizing staging. The **in-AWS Watchtower platform slice** (ADR-018) is staging's destination and must be deployed (its own platform-plane build).
- *Guardrail:* keep the Alloy **config** as a shared module consumed by both envs' sidecars/gateways; the **only per-env override is the exporter destination**. Watchtower stays out of product prod (prod → managed vendor) — the platform Watchtower slice serves staging + dogfooding, not a product's prod.

---

## ADR-017 — Build once, promote by digest (immutable artifact across environments)
**Status:** Accepted · *Refines ADR-004*

**Context.** Why is it safe to **skip the prod scan**? Not because "staging already scanned it" — that conflates the build plane with a runtime environment. The real reason is **immutable artifact promotion**. A pipeline that **rebuilds per environment** cannot make the guarantee, because prod would run different bytes than the gate approved.

**Decision.**
1. **Build + scan exactly once**, off a commit. Tag immutably and reference downstream **by digest** (`image@sha256:…`). **Never `:latest`, never rebuild per env.**
2. Staging deploys digest X; prod deploys the **same** digest X. Prod is covered because it runs **the same bytes** that passed the gate.
3. **Promotion = the approval gate, not a build job.** staging→prod is "approve digest X for prod" — and the auditable who/what/when record (ties to ADR-004's AWS-adjudicates trail). **No CodeBuild in the prod path;** prod is pure CodeDeploy of a known digest.
4. This is the guarantee **blue/green** already relies on (blue + green run the same image; instant rollback because the artifact is identical). Cross-environment promotion is that same idea on a longer axis.
5. **Corollary:** anything differing between staging and prod is **injected at runtime** (config, endpoints, OTLP target, secrets), never baked in. "Immutable promotion" and "the app knows nothing about its environment" (ADR-016) are the same discipline from two angles.

**Consequences.**
- *Gain:* prod runs exactly what the gate passed; promotion is an auditable approval, not a rebuild; rollback is instant (same artifact); the scan runs once, not per env.
- *Cost:* requires an artifact registry + a promotion/approval stage, and the pipeline must thread a **digest** (not a tag) through environments.
- *Guardrail:* the current pipeline (`platform#10`) builds in CodeBuild and deploys straight to prod — it must be **reshaped to build-once + promote-by-digest with no prod CodeBuild**. Open item: confirm one image is promoted, not rebuilt per env.

---

## ADR-018 — The platform/ops plane, and a clean account-isolation seam
**Status:** Accepted · *DEBT noted on account split* · *Amended 2026-07-02: the in-AWS Watchtower slice is **deployed** (Tempo + Grafana, platform-repo modules) but **co-located in the staging VPC**, not yet a separate platform account/VPC — a pragmatic warm-minimal start. This is the accepted single-account DEBT (§4) applied to the platform plane too; the Terragrunt/IAM seam is preserved so the split stays a config change, not a rewrite. Product prod still goes to Grafana Cloud (managed vendor), so "prod depends on Watchtower = no by construction" holds.*

**Context.** A recurring confusion: "does prod depend on Watchtower?", "is the SonarQube server prod?". Durable in-AWS **Watchtower-as-a-service**, the **SonarQube server**, and **throwaway dogfooding probes / example apps** used *while building* Watch / Watchtower / Conduct are infrastructure for **building the products** — not the production environment **of** any product.

**Decision.**
1. **Name a `platform` / `ops` / `tooling` plane** distinct from any product's prod. Durable Watchtower-as-a-service, the SonarQube **server** (durable: gate config, history, coverage trends), and dogfooding probes live there. Each product's prod path goes to the **managed vendor** — so "does prod depend on Watchtower?" is **no by construction.**
2. **Build-time gates vs runtime observability are separate planes.** The SonarQube **scan** is a CodeBuild pipeline step (reads *source*; gates **entry into** staging — it is not a property *of* staging). The SonarQube **server** is durable shared platform infra, **not** lifecycle-coupled to the throwaway staging stack. Local convenience grouping (Alloy + Grafana + Sonar in one compose) ≠ deployed-topology grouping.
3. Running throwaway probes that export to the in-AWS Watchtower **while developing the platform** is legitimate **platform-development telemetry**, not application-prod telemetry.
4. **Account isolation (accepted DEBT).** Staging + prod share **one AWS account** today — known, written-down debt, not a settled design (shared IAM blast radius, shared quotas, staging can affect prod). Target: **separate accounts per plane/env** under an Org with cross-account role assumption. The account-split question and "what plane does Watchtower live in" are the **same** question. Keep the Terragrunt/IAM seam (env-level account id + provider assume-role) so the split is a **later config change, not a rewrite** — splitting *after* assuming a shared account is painful.

**Consequences.**
- *Gain:* "prod depends on Watchtower?" is unambiguously no; the account split becomes configuration, not a refactor; Sonar server/history isn't tied to ephemeral staging.
- *Cost:* another named plane to model; the multi-account target is deferred (debt), with shared-account blast radius until it lands.
- *Guardrail:* don't lifecycle-couple platform-plane infra (Watchtower, Sonar server) to product stacks; keep the account seam clean even while single-account, so ADR-005's "leave seams clean" holds for environment isolation too.

---

## ADR-019 — Staging mirrors prod (ha); cost is controlled by ephemerality, not a leaner architecture
**Status:** Accepted · *Refines ADR-015 (reverses "staging is lean")* · *Amended 2026-07-02: for staging + the co-located observability slice, cost is now controlled by **scale-to-minimal (warm standby), not destroy/recreate**. They serve continuous CI/CD — staging is the DAST + functional-smoke gate target and the slice is its telemetry backend — so tearing them down each release (and eating the DNS negative-cache / re-auth churn) isn't worth it. `desired_count` carries `ignore_changes` so tasks scale down when idle without Terraform fighting it. This refines §2's ephemerality for these two; the `terragrunt destroy` / recreate loop still exists for a clean slate.*

**Context.** ADR-015 made **staging lean** (public subnets, no NAT) to save money, treating it as a cheap throwaway. But staging's whole job — the authoritative **build → scan → blue/green deploy → expand-migration rehearsal** (ADR-004 / ADR-017 / #12) — is only trustworthy when staging is **as close to prod as possible**. A lean staging that differs from prod (no NAT, public-subnet placement, different egress) doesn't actually exercise the prod topology, and it forced lean-specific workarounds prod never needs (no-NAT egress for the VPC escalation/intake Lambdas + the migration hook). **Fidelity beats lean-cost.**

**Decision.**
1. **Staging runs the `ha` profile — the same topology as prod** (private subnets + NAT, the ADR-005 shape). What passes staging genuinely reflects prod, and there are no lean-only egress hacks.
2. **Cost is bounded by *time*, not *shape*:** staging is **ephemeral** — `terragrunt destroy`-ed (or scaled to 0 tasks) **between releases** and recreated for a release run. At a ~weekly cadence it meters only during the release window, preserving ADR-015's "< $100/mo personal" goal via ephemerality.
3. **Smaller, not leaner:** when up, staging may run **fewer tasks + smaller instance sizes** and **single-AZ RDS** (it's disposable) — but the **same topology** (NAT, private subnets) as prod. Shrink the dials, don't change the shape.
4. This **reverses ADR-015's "staging is lean."** The lean *toggle* still exists for a truly-throwaway personal sandbox, but **staging is `ha`-ephemeral, not lean.**

**Consequences.**
- *Gain:* build/scan/deploy/migrate rehearse in a prod-identical environment (real fidelity); the #27 lean-egress work is moot — staging keeps NAT.
- *Gain:* **legitimate security testing.** A prod-faithful staging is a real DAST / penetration-test target (the actual private-subnet/NAT topology, SG/listener/IAM wiring) — not a lean stand-in with a different attack surface. Because it's ephemeral + disposable with no real data, aggressive/fuzzing/destructive scans are safe and prod is never touched. Pairs with build-time SAST (the Sonar gate, ADR-004): SAST at build, DAST/pentest against the running replica.
- *Gain:* cost stays bounded by destroying staging between releases, matching the weekly cadence; recreate is ~15 min wall-clock per release.
- *Cost:* staging meters ≈ prod (~$0.18/hr) **while up** — accepted, time-bounded.
- *Scope note:* this is the **network/compute/HA** axis. Per the ADR-016 amendment, staging's **telemetry topology also mirrors prod** (sidecar + gateway) — the only telemetry difference is the exporter's last hop (staging → in-AWS Watchtower slice, prod → vendor).

---

## ADR-020 — Multi-account isolation: cross the seam now (prod alone; clean management; cross-account promote)
**Status:** Accepted · *Resolves the account-split DEBT in ADR-018 · Refines ADR-017 (promote-by-digest across accounts)*

**Context.** ADR-018 kept account isolation as **written-down DEBT**: one account, with a clean env-level "account id + provider assume-role" **seam** so a split would later be config, not a rewrite. But **a seam you never cross is a seam you don't have** — untested cross-account config fails exactly when you split under pressure. And the debt is real *now*: product **prod shares an IAM blast radius, service quotas, and account boundary with a staging that ADR-019 deliberately makes a DAST / fuzz / pentest target.** The estate is currently **disposable and recreated daily**, so crossing the seam is *cheapest today* — no data to migrate, just a re-lay. Decision: **cross it now, for prod**, rather than carry untested debt.

**Decision.**
1. **An AWS Organization; the existing account (614933206631) creates it and becomes the management account, kept clean** — org + account governance + consolidated billing only, **no workloads**. Root hardened (MFA, no access keys).
2. **Two member accounts along the plane boundary:** `watch-prod` = the **product-prod plane**; `watch-nonprod` = the **build/CI/dogfood plane** (staging + the platform slice: ECR, pipeline, connection, ci-trigger, Watchtower/Tempo, Sonar). This makes "**prod ⊥ Watchtower** by construction" (ADR-018 §1) *physical*, and quarantines staging's aggressive security testing from prod.
3. **State: centralized in the management bucket initially; per-member state buckets are a later hardening.** The cross-account *deploy* (provider assume-role) is the crux and is proved first; keeping state in the management bucket (`watch-tfstate-<mgmt>`, keyed by path as today) avoids per-member state-backend bootstrap while the deploy path is validated. Full per-member state isolation (each member owns its bucket + lock table) is the target, staged after the deploy path is proven. *(Deviation from the original "each member owns its state" — recorded per the flag-deviations discipline.)*
4. **Cross-account promote-by-digest (the crux — proves ADR-017 across the boundary).** ECR + the pipeline stay in `watch-nonprod`; `watch-prod` pulls the **same image digest** cross-account (ECR repo policy → prod exec role); the pipeline deploys prod via a **cross-account CodeDeploy/ECS role** (artifact-bucket KMS shared cross-account). If a single digest promotes across accounts, ADR-017 is real, not theoretical.
5. **Terragrunt targets each account** via the env.hcl `account_id` + generated-provider `assume_role`/`allowed_account_ids` seam ADR-018 reserved — now *used*, per env.
6. **Prod owns its own everything in `watch-prod`:** ACM cert + Cloudflare validation, CloudFront status page, the Grafana-Cloud-token SecureString (`.env`/`get_env` unchanged — same values, applied into prod), its budgets, and its `watch-bootstrap`/`watch-ro` roles. `watch-nonprod` owns the foundation + staging + the obs slice.
7. **The org + member accounts are themselves Terraform** (`aws_organizations_organization` + `aws_organizations_account`, `prevent_destroy` — never let `destroy` close an account), managed from the management account. Account creation (root email per account via `+`-aliasing, billing) is the **one human/root step**; the cross-account wiring is code.

**Consequences.**
- *Gain:* prod's blast radius, quotas, and IAM are physically isolated from a DAST-fuzzed staging; "prod depends on Watchtower = no" is enforced by the account boundary; the promote-by-digest + cross-account deploy pattern is **proven, not assumed**; the daily teardown/recreate loop now exercises the multi-account path every cycle.
- *Cost:* **~$0** — Organizations + member accounts are free, consolidated billing, pay only for resources (free tier is shared org-wide, not multiplied; in-region cross-account transfer is negligible). Real cost is the **cross-account IAM plumbing** (ECR pull policy, cross-account CodeDeploy role, per-account bootstrap) and a **one-time re-lay** of the disposable estate into the member accounts.
- *Guardrail:* keep the management account clean (no workloads ever); `prevent_destroy` on accounts; secure the management root; the split is **prod-first** — a 3rd account (staging alone) is a later step only if staging+platform coupling bites.

**Crossing the seam — proven, plus the gotchas it surfaced (2026-07-03).** The estate was re-laid into the two member accounts and the crux (decision 4) was validated end-to-end.
- **Cross-account promote-by-digest: PROVEN.** A CodeDeploy blue/green in `watch-prod` — driven by the nonprod pipeline's identity assuming the `watch-prod-deploy` role — registered a digest-pinned task def and shifted traffic to a green task set that **pulled the image from the nonprod ECR across the account boundary** (ECR repo policy + prod exec role). ADR-017 is real across accounts, not theoretical.
- **New-account activation holds (external, expected).** Fresh Organizations member accounts sit under a fraud-prevention hold that **blocks CloudFront** ("account must be verified") and pins the **CodeBuild** account-level concurrent-build limit to **0** ("Cannot have more than 0 builds in queue") *even though per-compute Service Quotas read 10*. Not a Service-Quotas knob — lifted only by an **AWS Support "Account & billing" case** (free on Basic) per account. Plan for it: a day-old account can stand up its estate but can't run CodeBuild or create CloudFront until verified. Draft: `platform/docs/architecture/support-case-newaccount-activation.md`. **The holds are NON-DETERMINISTIC per account, and can surface over time** — which subset an account draws is an independent AWS risk decision, *not* a property of the env or our config: as it settled, **prod drew CloudFront**, and **nonprod drew *both* CodeBuild and CloudFront** — so **three** support cases, not two (nonprod: CodeBuild + CloudFront; prod: CloudFront). An earlier check had shown nonprod clear on CloudFront, so **a hold can appear on an account you thought was fine** — re-check per account before filing; a one-time all-clear doesn't hold. Sibling accounts created together can differ; don't assume parity, and don't chase a config fix (both frontends use the same module — the only difference is the account). Case text: `platform/docs/support-cases.md`.
- **Member-account console access needs an IAM identity.** The **root user cannot switch roles**, so you can't reach a member account's console as management-root. Create an IAM admin user in management (or use IAM Identity Center), then switch-role into `OrganizationAccountAccessRole` (`https://signin.aws.amazon.com/switchrole?account=<member>&roleName=OrganizationAccountAccessRole`). CLI cross-account uses the same role via `scripts/lib/xacct.sh` (assume from base management creds — reset base creds before each hop; the assumed creds can't read the management state bucket, so run `terragrunt output` first, assume after).
- **IAM role-name collisions across composed modules.** `modules/prod-deploy` composes `codedeploy` (service role) + `xacct-deploy-role` (the cross-account assume role); both derived `watch-prod-deploy` and one 409'd. The cross-account role keeps the predictable name `watch-prod-deploy` (the pipeline references its ARN); the CodeDeploy **service** role is now `…-codedeploy`.
- **Refinement — decouple the API hostname from the status/CloudFront record.** `prod/dns` (the `watch.<domain>` → ALB record, depends only on `app`) is split from `prod/dns-status` (the `status.<domain>` → CloudFront record, depends on `frontend`), each record `count`-gated in `modules/dns-records` on its target being set (`moved` blocks adopt the pre-split staging state, no churn). So a CloudFront outage/hold blocks **only** the status page, never the API by name — validated: `watch.davestanton.com` served 200 with a valid cert while `status.davestanton.com` stayed parked on the held CloudFront. A new stack ⇒ `teardown.sh` updated (dependents-first).

---

## ADR-021 — Incident timeline: unified event stream + annotations, feeding RCA
**Status:** Accepted · *Refines ADR-011 (Comment); relates to ADR-007/010 (Transition), §8 AI triage*
*(For cases, superseded by ADR-069's `CaseEvent`; `TimelineEvent` remains for Problems.)*

**Context.** The incident detail view is where an escalation's whole story should live — human notes, escalation-engine narrative (auto-escalation / SLA / paging), and AI-assisted triage (§8, #17) — and it is the natural input to a root-cause writeup. Today `Transition` records state changes (authoritative, commit-Lambda-written, ADR-007/010) and a flat `Comment` records human notes; `_timeline` merges them. But `Comment` can't represent automated/AI entries (its `author` is a `User` FK, so a system note renders "unknown"), and nothing lets you **annotate a past event** ("this escalation shouldn't have fired", "root cause starts here") for RCA.

**Decision.**
1. **`Transition` stays unchanged** — the authoritative, provable, sole-Lambda-written state-change audit (ADR-007/010). This change does not weaken it.
2. **`TimelineEvent`** replaces `Comment`: `incident`, `type ∈ {note, system, ai}`, `actor` (username / `system:…` / `argus`), `body`, `data` (JSON), `occurred_at`. `note` = human message; `system` = escalation-engine narrative; `ai` = AI-assisted triage findings. Existing `Comment`s migrate to `TimelineEvent(type=note)`; `Comment` is dropped.
3. **`Annotation`** — a human note/tag attached to **any** event via a **`GenericForeignKey`** (targets a `Transition` *or* a `TimelineEvent`): `author`, `body`, `tag ∈ {note, unexpected, root-cause, contributing}`, `created_at`. Annotating is orthogonal to the event's own authorship, so any event — including an authoritative `Transition` — can be marked up for RCA **without touching the escalation write-path**.
4. **Timeline** = merge(`Transition`s, `TimelineEvent`s) ordered by `occurred_at`, each carrying its annotations; rendered on `/ui/` (extends `_timeline`). Adding a note, and tagging any event, are HTMX actions on the `#incident-body` partial.
5. **Emission:** auto-escalation writes a `TimelineEvent(type=system)` (SLA/paging narrative) alongside its `Transition`; a service (+ API) posts `TimelineEvent(type=ai)` — the hook for AI-assisted triage (#17).
6. **RCA:** an assembly renders the full annotated timeline to structured **Markdown** (download/copy on the detail page) — the clean, reviewable RCA input. An **AI-drafted RCA** (Amazon Bedrock / Claude Sonnet, behind `flags.is_enabled`, ADR-003 — see **ADR-033** for the provider choice) is the immediate follow-up, consuming the same assembly.

**Consequences.**
- *Gain:* one incident-history surface for human/engine/AI entries; any event is annotatable for RCA; the RCA input falls out of the timeline for free.
- *Gain:* `Transition` keeps its integrity as the provable audit — annotations layer on via GFK, never mutating it or the sole-writer path.
- *Cost:* `GenericForeignKey` gives up DB-level FK integrity for annotation targets and adds a contenttypes lookup. Accepted for a low-volume, human-paced timeline (ADR-001) — annotation reads are per-incident and small.
- *Cost:* two concepts (`TimelineEvent` + `Annotation`) vs one flat `Comment`. Accepted — they answer different questions (*what happened* vs *commentary on what happened*).
- *Guardrail:* UI/API writes go through `incidents.services` + tier-or-above permissions (ADR-001/008); the AI-drafted RCA follow-up is flag-gated with both branches tested (ADR-003); new code is held to ≥90% coverage + green Sonar.

---

## ADR-022 — Session Check: on-demand error-span lookup by session / user
**Status:** Accepted · *Realizes #31; rides the event webhook #29; relates to the observability plane*

**Context.** A partner (or a user) reports "something's off with these sessions"; today that means manually pulling traces per session and eyeballing for error spans. This is the **inverse of an incident** — *go look for problems* rather than *a human declared one* — and a natural dogfood of our webhooks + observability. The make-or-break is being able to **query traces by an id we control**, which requires ids on the spans and a queryable trace backend.

**Decision.**
1. **Span tagging (the prerequisite).** A middleware stamps two attributes on the active span:
   - `session.id` = a **non-secret per-session correlation UUID** (minted + stored in the Django session). **Never the session auth key** — that's a credential and must not be displayed/shared. This id is safe to show, copy, and paste into a ticket.
   - `session.user` = **keyed** `HMAC-SHA256(SESSION_USER_HMAC_KEY, <reporter-facing user/customer id>)`, truncated. Keyed ⇒ not brute-force reversible; the key is a **stable, non-rotated** per-env secret (rotation orphans emitted spans).
   Both must be searchable in the trace backend (Tempo TraceQL).
2. **Self-serve the id.** The `/ui/` header shows the logged-in user their `session.id` (copyable), so a real user can report it — session-id is the **primary** lookup; `session.user` is the fallback when another system has only the user.
3. **`SessionCheck` + `ErrorSpan`.** A `SessionCheck` (subject_kind {session|user}, subject_hash, window, source {partner|e2e|manual}, status {queued|running|done|indeterminate}, verdict {clean|errors_found|aged_out}) yields zero-or-more `ErrorSpan`s (trace_id, span_id, name, service, status, http_status, ts). Parallels Incident/Transition. Only **hashes** are persisted — no plaintext PII in Watch's DB.
4. **Trace-store seam.** `trace_store.find_error_spans(subject, window)` with a **provider** (`tempo` via TraceQL now; `none` no-op; vendor/Grafana-Cloud deferred), swappable like `flags`. Hermetic tests inject a fake provider.
5. **Flow + local mode.** Inbound webhook (token auth, shared-secret like intake) → create a `SessionCheck` → **run synchronously in local mode** (`CHECKS_LOCAL_MODE`, default on) via `incidents.services`; in the cloud it enqueues to SQS and a worker calls the same service (the ADR-010 "one decision implementation" discipline). "Error span" = OTel span `status = ERROR` for v1.
6. **Trust + E2E dogfood.** Tail-sampling **always keeps error spans**, so a **zero-error result is trustworthy**; a session past trace **retention** returns `aged_out`, never a false `clean`. On a passing E2E, fire an **outbound** webhook (the correlation id), **fire-and-forget**, that returns **inbound** as a `source=e2e` check — giving error-span coverage of what the test exercised *and* a live proof the outbound→inbound webhook path works (local + staging).

**Consequences.**
- *Gain:* the partner-report workflow is one webhook; error spans on a "green" E2E become visible without failing tests; the webhook round-trip self-tests both directions.
- *Gain:* one decision implementation (services) shared by the local sync path and the cloud worker; trace backend is swappable per env behind the seam.
- *Cost:* the span-tagging middleware + a stable HMAC key are a hard prerequisite; high-cardinality `session.id`/`session.user` must be indexed for TraceQL search.
- *Cost:* v1 defers the SQS/worker + the vendor (Grafana Cloud) trace store — the local synchronous path proves the domain first.
- *Guardrail:* only hashes stored (no PII); webhook is M2M shared-secret (not a user session, ADR-008); new code held to ≥90% coverage + green Sonar; the outbound E2E webhook never blocks the test.

---

## ADR-023 — Outbound event webhook: HMAC-signed server-to-server event delivery
**Status:** Accepted · *Realizes #29; the outbound counterpart of intake (ADR-009); unblocks the Session Check cloud path + E2E dogfood (ADR-022)*
*(Event names amended by ADR-069/073 (`case.*`); generalized by ADR-073: case filters, retries, admin-only.)*

**Context.** Watch needs to **push** domain events to other systems — the reusable primitive behind the Session Check E2E dogfood, ChatOps, external dashboards, and future integrations. It is the outbound counterpart to the inbound intake webhook (ADR-009): same M2M discipline, opposite direction. A browser can't be a target (that's SSE, #28) — this is server↔server.

**Decision.**
1. **`WebhookSubscription`** (url, secret, `event_types` filter — empty = all, active) registers a receiver. **`WebhookDelivery`** (subscription, event_type, event_id, payload, status {pending|delivered|failed}, status_code, attempts, error) is the per-attempt audit — the outbound mirror of the intake trail.
2. **`events.emit(event_type, payload)`** is the single fan-out: it builds a canonical envelope `{event, id, at, data}`, creates a `WebhookDelivery` for each matching active subscription, and — in **local mode** (`WEBHOOKS_LOCAL_MODE`, default on) — POSTs synchronously; the cloud path records `pending` and enqueues to SQS for a worker (deferred, like ADR-022). Emission is **fully guarded — it never raises into the domain**, so a bad subscriber can never roll back an escalation.
3. **Signing.** Each POST carries `X-Watch-Signature: sha256=HMAC(secret, raw_body)` + `X-Watch-Event` — receivers verify authenticity + integrity (the GitHub/Stripe pattern), the outbound analogue of intake's shared secret.
4. **Emitted from `services`** (ADR-010 "one decision implementation"), so the same events fire whether a human or the auto-escalation Lambda drove the change: `incident.created`, `incident.escalated`, `incident.resolved`, `check.completed`. `event_id` gives receivers at-least-once dedupe (ADR-009 discipline).
5. **Surface.** Admin + a thin `/ui/webhooks` (subscriptions + recent deliveries) to register receivers and see the delivery log.

**Consequences.**
- *Gain:* one push primitive serves the Session Check dogfood/health-check, ChatOps, and integrations; delivery is auditable per attempt; signing gives receivers real verification.
- *Gain:* emitting from `services` means auto-escalation events fire too, not just human-driven ones.
- *Cost:* local-mode delivery POSTs synchronously in the domain path (a documented dev caveat; cloud enqueues). v1 defers the SQS worker, retry/backoff, and a delivery-replay UI.
- *Guardrail:* emission never raises into the domain (guarded) so it can't roll back state; secrets are per-subscription and never logged; new code held to ≥90% coverage + green Sonar.

---

## ADR-024 — Status page live updates via SSE (server→browser push)
**Status:** Accepted · *Realizes #28; refines ADR-005/011; the server→browser complement of the server↔server webhook (ADR-023)*

**Context.** The status SPA polls `/api/status` every 10s — wasteful and laggy. We want near-real-time posture. A static SPA on CloudFront can't be a webhook target (that's server↔server, ADR-023); pushing to the **browser** means a client-held connection to the **API origin**. Of SSE / WebSocket / smarter-polling, **SSE** fits a one-way read-only feed with the least infrastructure.

**Decision.**
1. **`GET /api/status/stream`** returns `text/event-stream`: it emits the current posture immediately, then re-checks each `STATUS_STREAM_POLL_SECONDS` and sends a `status` event on change (a `:keepalive` comment otherwise). It **recycles after `STATUS_STREAM_MAX_SECONDS`** (the `EventSource` auto-reconnects) so no worker is pinned forever. `Cache-Control: no-cache` + `X-Accel-Buffering: no` so CloudFront/proxies don't buffer the stream.
2. **Posture is factored** into `health.status_posture()`, shared by the `/api/status` snapshot and the stream — one source of truth.
3. **Point `EventSource` at the API origin** (ALB / `watch.<domain>`), never CloudFront (which buffers streams) — the SPA already fetches `/api/status` cross-origin, so it's the same CORS pattern (`STATUS_PAGE_CORS_ORIGIN`).
4. **The SPA prefers SSE**, falling back to polling only where `EventSource` is unavailable; `EventSource` auto-reconnects on drop. **Honest degradation (ADR-005) preserved:** on disconnect the page keeps the last-known posture and flags "unreachable"/stale until it reconnects.

**Consequences.**
- *Gain:* near-real-time posture over **one** long-lived connection instead of a poll every 10s; the change is contained (one endpoint + a factored posture fn + an SPA effect).
- *Cost:* an SSE holds one worker/connection per viewer — fine at the status page's low viewer counts; the recycle bound + keepalives cap the exposure. Django sync workers limit concurrency (a documented caveat; an async worker model is the scale path).
- *Cost:* `time.sleep`-driven server-side polling is coarse (v1); true push (Valkey pub/sub on transition writes) is the later refinement.
- *Guardrail:* the stream is bounded (recycles) + testable (generator parameterized by iterations); public read-only aggregate counts only (ADR-005); new code held to ≥90% coverage + green Sonar.

---

## ADR-025 — Realize the async cloud path: SQS + an ECS worker (same image, different command)
**Status:** Accepted · *Realizes #32; realizes the deferral in ADR-022 (Session Check) and ADR-023 (event webhook); mirrors ADR-010 discipline*

**Context.** ADR-022 and ADR-023 both run their work synchronously in the request under `CHECKS_LOCAL_MODE`/`WEBHOOKS_LOCAL_MODE` (default on) and *defer the cloud path to "an SQS worker"*. In cloud mode the durable row is already created — `SessionCheck=queued`, `WebhookDelivery=pending` — but nothing consumes it, so the work strands. We want the real async path: enqueue on write, a worker drains it, retries survive a crash, poison messages land in a DLQ. Two knobs already gate the split; we need the queue + the consumer behind them.

**Decision.**
1. **A `queue` seam** (`incidents/queue.py`), same provider discipline as `flags`/`trace_store`: `enqueue(kind, id)` dispatches to a provider — `local` (no-op; local mode never enqueues) or `sqs` (`boto3` `send_message` of `{"kind","id"}` to `WATCH_QUEUE_URL`). `set_provider_for_tests` for hermetic both-branch tests. The domain never imports boto3 directly (ADR-003 spirit).
2. **Enqueue on write, in cloud mode only.** `checks.create_and_run` and `events._deliver` already branch on their `*_LOCAL_MODE`; the cloud branch now calls `queue.enqueue("check", check.id)` / `queue.enqueue("delivery", delivery.id)` after the row commits. Emission stays guarded — enqueue failure is logged, never raised into the domain.
3. **The worker is the same image, a different command** — `manage.py run_sqs_worker` (build-once/promote-by-digest; no second artifact). It long-polls SQS, and for each message dispatches by `kind` to the **one services implementation** (ADR-010): `check` → `checks.run_session_check(SessionCheck.objects.get(id))`; `delivery` → `events.redeliver(WebhookDelivery.objects.get(id))`. Success → `DeleteMessage`; an exception → the message returns after the visibility timeout; after `maxReceiveCount` the queue redrives it to a **DLQ**. Idempotent by construction (`run_session_check` clears+recomputes; delivery keys on `event_id`), so at-least-once redelivery is safe.
4. **Infra (platform):** an SQS queue + DLQ per env and a **worker ECS service** — it reuses the app's `container_definitions` with the app container's `command` overridden to `run_sqs_worker` and `portMappings=[]` (**no ALB/target group**, plain ECS rolling deploys, `desired_count` low). Task-role IAM is least-privilege and split: the **app** role gets `sqs:SendMessage`; a separate **worker** role gets `sqs:ReceiveMessage`/`DeleteMessage`/`GetQueueAttributes` **plus `SendMessage`** (a completed check emits `check.completed`, which itself enqueues a delivery). All of it lives **inside `modules/app`, gated on `enable_worker`** (default false → prod untouched: no queue, no worker, no new IAM) rather than a standalone stack — so it shares the app's create/destroy lifecycle (no `teardown.sh` `ENV_STACKS` surgery) and the worker task-def reuses the module's `container_definitions` local directly. The three new task-def secrets (`SESSION_USER_HMAC_KEY`, `CHECKS_WEBHOOK_SECRET`, `WEBHOOK_ECHO_SECRET`) are generated in the config stack (`secrets-appconfig`) and injected by ARN via the `secrets` block, same discipline as the Django/intake secrets. *(Deviation from the first draft, which proposed separate `app/queue`+`app/worker` Terragrunt stacks — folded into the app module for lifecycle+reuse.)*
5. **Flip staging to cloud mode** to exercise it for real: `CHECKS_LOCAL_MODE=0`, `WEBHOOKS_LOCAL_MODE=0`, `TRACE_STORE_PROVIDER=tempo`, `WATCH_QUEUE_URL=…`. Prod follows once staging is proven.

**Consequences.**
- *Gain:* the request returns immediately; slow trace queries and partner POSTs move off the hot path; a worker crash loses nothing (the row + the SQS message both survive); poison messages isolate in the DLQ instead of wedging the queue.
- *Gain:* one worker drains **both** kinds — Session Check and webhook delivery share the queue + consumer; the same image runs API and worker, so a promoted digest updates both.
- *Cost:* a standing worker service (min 1 task) + a queue to operate; at-least-once means consumers must be idempotent (they are). Retry/backoff is SQS-native (visibility timeout + redrive), not app-tuned — a documented v1 caveat.
- *Guardrail:* least-privilege split roles (send vs receive), DLQ bounds blast radius, the seam keeps boto3 out of the domain, both provider branches unit-tested; new code held to ≥90% coverage + green Sonar.

---

## ADR-026 — Multi-vendor trace store for Session Check (own telemetry + query-only adapters)
**Status:** Accepted · *Realizes the deferral in ADR-022; refines the `trace_store` seam* · *Amended by ADR-066: Watch's own prod telemetry is read from Sumo (`sumologic`).*

**Context.** ADR-022's Session Check queries a trace backend for a session's error spans, and left the vendor impl deferred (only `none` + in-VPC `tempo`). Two distinct needs surfaced: **(a)** query Watch's **own** prod telemetry — which goes to **Grafana Cloud** (ADR-016 §2), not an in-VPC Tempo; and **(b)** use Watch as an **SRE tool against *existing* telemetry at work** — **Datadog** and **Sumo Logic** — where Watch does **not** own ingest and the traces are put there by unrelated systems.

**Decision.**
1. **One provider per backend behind the existing `find_error_spans(subject_kind, subject_hash, window)` seam** — `TRACE_STORE_PROVIDER` ∈ `none | tempo | grafana_cloud | datadog | sumologic`. Each provider builds a vendor query for "spans where the subject attribute = the hash **and** status = error, in the window", calls the vendor API, and **normalizes to the same span dict** (`trace_id, span_id, name, service, status, http_status, ts`) that `ErrorSpan` stores. A backend that can't answer raises `TraceStoreError` → the check is **indeterminate**, never a false `clean`.
2. **The queries are read-only adapters; Watch owns ingest only for its own telemetry.** `tempo`/`grafana_cloud` are Watch's own spans (session-tagged by the middleware, ADR-022). `datadog`/`sumologic` point at **work** telemetry — **no gateway/export/ingest work here, and their ingest cost is not ours**. All Session Check does is issue queries.
3. **Per-vendor query APIs, shared normalization:**
   - `grafana_cloud` = **Tempo** (identical TraceQL `{ span.session.id = "…" && status = error }` + response as `tempo`), just **HTTPS + HTTP basic auth** (user = Tempo instance id, password = an access-policy token). It subclasses the Tempo provider.
   - `datadog` = **APM v2 spans search** (`POST /api/v2/spans/events/search`), query `@session.id:<hash> status:error`, `DD-API-KEY` + `DD-APPLICATION-KEY` headers. Only **indexed** spans (retention filters) are searchable — Datadog's analogue of our tail-sampling keep-policy.
   - `sumologic` = **async Search Job API** (create job → poll to *DONE GATHERING RESULTS* → fetch messages), basic auth (accessId:accessKey), region endpoint.
4. **Auth is config, secrets via SSM in prod** (tokens/keys never in code/state), same discipline as the other app secrets. Querying is **not per-query billed** anywhere; ingest/retention/indexing is — so Session Check's read pattern is cheap, and the only cost lever is *what's kept* (our tail-sampling for own telemetry; the work systems' retention for theirs).

**Consequences.**
- *Gain:* Session Check works against Watch's own prod telemetry (Grafana Cloud) **and** as an SRE tool over existing Datadog/Sumo telemetry, all behind one seam, one normalized result, provider chosen by config.
- *Cost / caveat:* the providers are unit-tested (query construction, auth, response parsing — all mocked), but **live-validated only against a real account**. Two documented assumptions to confirm before prod use: exact **Datadog span attribute field names** (`resource_name`, `custom.http.status_code`, `start_timestamp`) and the **Sumo tracing query dialect** (`_view=spans`, span field names) — both isolated to their provider + kept configurable.
- *Guardrail:* a backend error is always `indeterminate` (never a false `clean`); secrets via SSM, never logged; new code held to ≥90% coverage + green Sonar.

## ADR-027 — Public self-service report surface on the status page (unauthenticated intake + Session Check)
**Status:** Accepted · *Refines ADR-011 (status page) and ADR-008 (auth boundary)*

**Context.** The status page (ADR-011) is public and read-only. We want a visitor experiencing a problem to *act* from it: **report an incident**, or **submit their own session id for a trace check** — with **no sign-in**. But every existing write path is gated: intake and the Session Check webhook are **machine-to-machine, shared-secret** (ADR-008/009/022), and the `/ui/` + action APIs are session-authenticated (ADR-008). A public form can't carry the M2M secret (embedding it in the SPA would leak it), so this needs a *new* class of endpoint: **anonymous writes**. That's a genuine new decision — it opens the first un-authenticated write surface in the system — so it goes through the ADR trail rather than being bolted onto the secret-gated webhooks.

**Decision.**
1. **Two new `AllowAny`, secret-less endpoints, distinct from the M2M webhooks:** `POST /api/report/incident` and `POST /api/report/check`. They **reuse the same services** as the authenticated paths — `create_incident_idempotent` (ADR-009 dedupe + one escalation execution, ADR-001/007) and `checks.create_and_run` (ADR-022) — so a public report is a *real* incident / a *real* check, not a second-class shadow. Source is stamped server-side: incidents get `source="status-page"`, checks get `CheckSource.SELF_REPORT` — the origin is never client-trusted.
2. **The abuse surface is bounded without auth**, since there's no secret to bound it:
   - **Per-IP throttle** (`SimpleRateThrottle`, scope `public_report`, `DEFAULT_THROTTLE_RATES` — `10/min` default, env-tunable via `PUBLIC_REPORT_THROTTLE` so a noisy source can be clamped without a deploy). CORS **preflights return no cache key** and don't spend the budget.
   - **Tight input validation**: incident `title` ≤200 / `detail` ≤2000 chars; the check `session` must match `^[0-9a-f]{32}$` (a non-secret uuid4 hex correlation id, ADR-022) — so the anonymous path can only enqueue **well-formed** work. The body is stored as the incident payload, never trusted/executed.
3. **No verdict leaks to the anonymous submitter.** The check endpoint returns only `{id, status}` — the error-span verdict is for the on-call, not the world. Incident reports return `{id, created}` (dedupe is honest: a repeat while OPEN is a `200` no-op, ADR-009).
4. **CORS for the write path mirrors the read path** (ADR-011): a small mixin answers the JSON-POST preflight and stamps `Access-Control-Allow-Origin = STATUS_PAGE_CORS_ORIGIN` (single origin in prod, `*` locally), `Vary: Origin`, no credentials. The endpoints use `authentication_classes = []` (no session, so no CSRF), exactly like the webhooks.

**Consequences.**
- *Gain:* the status page becomes a two-way surface — a visitor can raise an incident or self-submit a session for a trace check in one click, no account — while every downstream invariant (idempotent intake, one escalation execution, paging on tier entry, Session Check semantics) is inherited unchanged.
- *Cost / caveat:* this is the system's **first anonymous write path**; the throttle + validation are the whole defense. If abused, the lever is `PUBLIC_REPORT_THROTTLE` (or a WAF rule / CAPTCHA later) — noted, not built. A public reporter can create incidents that page the on-call, which is the intended behavior but also the abuse vector; the per-IP cap keeps a single source from flooding the rota.
- *Guardrail:* source is server-stamped (never client-trusted); verdicts aren't exposed to anonymous callers; held to ≥90% coverage + green Sonar; both throttle branches (allowed / `429`) and the preflight-skip are tested.

## ADR-028 — Per-environment ops status + digests: schema-less ingest, authenticated display
**Status:** Accepted · *Migrates the useful half of the `hermit-watch-gen` precursor*
*(1.0 audit: the reads are `GET …/status/latest` and `GET …/digests`.)*

**Context.** A precursor project (`hermit-watch-gen`) runs an external AI-SRE agent that, per environment, produces (a) a rich **ops status** object and (b) periodic **health digests** (markdown, pasted into Slack), and serves them behind a token page. We want that **ops-facing detail in Watch** — richer than the public posture (ADR-011) — but **Watch is only the store + display**: the existing tooling keeps generating the content and just re-points its POSTs at Watch. So Watch adds no AI, no triage, no scheduler, no "service" model. Two things make this unlike the rest of Watch's API: the status has **no rigid schema** (the posted JSON itself defines the groupings), and everything is keyed by **environment** (`prod`/`nonprod` today).

**Decision.**
1. **Two tiny models, both keyed by a free `environment` string** (validated `^[a-z0-9-]+$`; `prod`/`nonprod` are seeded/used now, a new label just works — no migration):
   - `EnvStatus { environment, payload: JSONField, created_at }` — `payload` is stored **verbatim, unvalidated** (opaque JSON). **Keep history**; the newest row per env is "current".
   - `Digest { environment, content: TextField (markdown), title, special: bool, created_at }` — `special` (the "speci" flag) marks a digest published **ad-hoc during an incident** vs the routine scheduled ones (default `false`). History per env, browsable.
2. **M2M ingest, env in the path** (mirrors the intake webhook's machine auth, ADR-008 — a shared secret `OPS_INGEST_SECRET` in `X-Watch-Ops-Secret`, never a human session):
   - `POST /api/environments/{env}/status` — body is arbitrary JSON, stored as `payload`.
   - `POST /api/environments/{env}/digest` — `{content, title?, special?}`.
   - Reads for the display: `GET .../status` (latest), `.../statuses` (history), `.../digests` (history, filterable by `special`).
3. **Schema-less display via a generic renderer.** The `/ui` (session-auth, ADR-008) shows an environment switcher → the current status rendered by **walking the arbitrary JSON** (objects → titled groups, arrays → item lists, scalars → key/value; light, optional heuristics: a `state`/`severity` value → coloured badge, a URL → link) — **never** assuming a `services`-shaped schema — plus the browsable digest pane (rendered markdown, a **Copy for Slack** button, a SPECIAL/ROUTINE badge). Any authenticated user may view.

**Consequences.**
- *Gain:* the ops team gets the detailed per-env status + Slack-ready digests inside Watch (one auth, one place), with the precursor tooling unchanged bar its endpoint URLs. The renderer is schema-agnostic, so the tooling can restructure its groupings freely without a Watch change.
- *Cost / caveat:* storing opaque JSON means Watch can't reason about the status (no validation, no querying inside `payload`) — deliberate; Watch is a dumb store here. `keep-history` grows unbounded; a retention trim is a later chore (noted, not built). The renderer must stay defensive (arbitrary depth/types, missing keys).
- *Guardrail:* ingest is server-secret-gated (never client-session), env is validated, payload never executed; display is session-auth'd; held to ≥90% coverage + green Sonar; the generic renderer is unit-tested against several unrelated JSON shapes so "no rigid schema" is real.

## ADR-029 — Per-user API keys for ops ingest (replaces the shared secret)
**Status:** Accepted · *Refines ADR-028 (auth)*

**Context.** ADR-028 gated the ops status/digest ingest with one **shared** `OPS_INGEST_SECRET` — fine to prove the concept, but anonymous (every post looks the same) and coarse (one secret for everyone). Moving this "more proper" inside Watch means **per-user API keys**: each user, once logged in, sees **their own** posting key in account settings and points their tooling at it — the same self-service model as their ntfy paging topic ([[release-demo-videos]] aside, cf. ADR-013's `NTFY_TOPIC_SECRET`).

**Decision.**
1. **Derived, not stored** (mirrors the ntfy topic): a user's key is `wk_{user_id}_{HMAC-SHA256(API_KEY_SECRET, "apikey:"+user_id)[:32]}`. It **encodes the user id** (so ingest is O(1) and *attributable*) with an HMAC suffix that's unguessable without the server secret. Nothing is persisted — the key is recomputed to verify and re-shown in settings; empty `API_KEY_SECRET` ⇒ keys are off.
2. **A real DRF authentication class** (`ApiKeyAuthentication`) reads `Authorization: Bearer <key>` (or `X-Watch-Api-Key`), resolves it to the user, and sets `request.user`. The ingest views become `IsAuthenticated` — so the poster is a first-class user and each `EnvStatus`/`Digest` records **`posted_by`**.
3. **Self-service surface:** the `/ui/settings` page shows the user their key + a ready POST example (env in the path, ADR-028), with a copy button — exactly like the paging topic. Session-auth, own-key-only.
4. **Replaces the shared secret** — `OPS_INGEST_SECRET` is removed (the feature shipped the same session and isn't wired to prod tooling yet, so there's nothing to migrate).

**Consequences.**
- *Gain:* posts are attributed to a user, keys are per-user (a leak is scoped to one person), and it's self-service — no admin hands out secrets. No new table; verification is a recompute.
- *Cost / caveat:* a derived key can't be revoked **individually** — rotation is global via `API_KEY_SECRET` (same tradeoff as the ntfy topic). Per-user revocation / rotation / last-used tracking would need a stored-key model — a later step, noted not built. The key is re-viewable in settings (session-auth), so it's a shown-repeatedly secret, not a shown-once one.
- *Guardrail:* `API_KEY_SECRET` via SSM in prod (never committed); constant-time compare; keys off when unset; both branches tested; ≥90% coverage + green Sonar.

## ADR-030 — Per-user rotation seed: one knob rotates all derived credentials
**Status:** Accepted · *Refines ADR-013 (ntfy topic) + ADR-029 (ops API key)*

**Context.** ADR-029's per-user API key and ADR-013's per-user ntfy topic are both **derived** (HMAC of a *global* secret + the user id) — great, except they can only be rotated *globally* (rotate the secret → everyone changes). We want **per-user** rotation without a stored-key-per-credential model. Insight (from the user): give each user **one rotation seed** stored on their record, mixed into *every* per-user derivation. Rotating that seed rolls **all** the user's links at once — today the ntfy topic + the ops API key, tomorrow an MCP link — with zero new per-credential plumbing.

**Decision.**
1. **`UserKeyring`** — a 1:1 with `User` holding a random `secret` (the rotation seed) + `rotated_at`. Created **at user creation** (a `post_save` signal), with a lazy `get_or_create` fallback so pre-existing users get one on first access.
2. **Every per-user derived credential mixes in the seed:** `api_key_for` → `HMAC(API_KEY_SECRET, "apikey:{id}:{seed}")`; the **per-user** paging topic → `…:{id}:{seed}` in its HMAC message. **Shared** credentials do NOT (the tier fallback topics stay global — no seed — since they're not one person's to rotate).
3. **Rotation is one action:** `rotate(user)` regenerates the seed; a **"Rotate my keys"** button in `/ui/settings` (session-auth, own-keyring-only) rolls the ntfy topic + API key together and re-renders the new values. A future credential that derives from the seed is covered for free.
4. **Two-tier revocation:** rotate one user's seed = revoke that user; rotate the global `API_KEY_SECRET`/`NTFY_TOPIC_SECRET` = revoke everyone. Still no per-*credential* revocation (all of a user's links move together) — an intentional simplicity/latitude trade the user chose.

**Consequences.**
- *Gain:* real per-user revocation/rotation with **no key-per-link table** and no change to the derive-don't-store model; new credential types inherit rotation automatically by mixing the seed.
- *Cost / caveat:* introducing the seed changes every user's *current* API key + user topic **once** (they re-copy from settings — nothing external depends on them yet). A user can't rotate just one link — all move together (by design). The seed is one more secret at rest (random per user, in Postgres).
- *Guardrail:* seed is CSPRNG (`secrets`); own-keyring-only rotation; both existing derivations proven to change on rotate and the old key to stop authenticating; tier topics proven unaffected; ≥90% coverage + green Sonar.

## ADR-031 — Generic ops-record model: Problem + RCA as thin records, generic timeline + links
**Status:** Accepted; *its standalone `Rca` record is superseded by ADR-069 (the RCA is the case's review stage). Problem stays.* · *Extends ADR-021 (timeline) toward a ServiceNow-`task`-style record set*
*(Incident record and INC-/RCA- numbering superseded by ADR-069 (`CASE-`); links resolve `CASE-` and `PRB-`.)*

*(1.0 audit: resolved by ADR-069/071. The RCA is the case's review stage, with sections, T3 approval and exports; there is no separate `Rca` record.)*

**Context.** Watch has **incidents** (rich, escalation-bearing) and **checks** (probes). We're accumulating information that wants two more record types — **problems** (understand a recurring root cause behind many incidents) and **RCAs** (assemble incidents/checks/traces into a writeup). In real ops these are **loosely** interconnected (a problem groups N incidents; an RCA references a few incidents + checks; a parent incident; a check that turns into an incident). The pull is toward the ServiceNow model where `incident`/`problem`/`change` all extend a `task` base and share number/state/work-notes/audit — but the goal is that shape **without** either a wide catch-all table or a sprawl of type tables, and **without** diluting the Incident, which carries genuinely relational machinery (tiers, SLA, Step Functions tokens, the dedupe partial-unique index, paging, on-call).

**Decision.**
1. **Incident stays rich and unchanged** — the *only* type with escalation / SLA / tiers / dedupe / paging. **Problem** and **RCA** are **thin** models: id, human `number`, title, `status` (own lifecycle — Problem: `open→investigating→known_error→resolved→closed`; RCA: `draft→in_review→final`), assignee, timestamps, small JSON (`data`) for the variable bits. No engine leaks out of Incident.
2. **The timeline becomes generic** (extends ADR-021): `TimelineEvent`'s target moves from a hard `incident` FK to a **GenericForeignKey**, so notes/system/AI events **and** annotations attach to *any* record. `Transition` (the escalation audit) stays **incident-only** — so an incident's timeline = Transitions + TimelineEvents, a problem/RCA timeline = TimelineEvents only. `services.timeline()` / `add_note` / `post_ai_event` take a record. **This changes TimelineEvent, not Incident.**
3. **One generic link table** (`RecordLink`): GFK `from` + GFK `to` + directed `kind` (`relates_to` / `caused_by` / `duplicate_of` / `blocks`), `unique(from, to, kind)`, with `created_by`/`created_at` and from/to indexes. Both ends generic, so a single table expresses "this RCA is caused by that incident," "this problem relates to these incidents," etc. — and it can point at a **Check** (or anything) without touching that model. Display is directional (→ outgoing / ← incoming) and each end's timeline gets a system event on link/create. (Effectively Jira issue-links.) The link kinds are a focused starter set; more (e.g. `groups`, `parent_of`) are additive TextChoices later.
4. **RCA is a first-class stored record.** Its `document` (markdown) is **seeded by assembly** — at creation you optionally pick a source incident and the document starts as `rca_markdown(incident)` (its annotated timeline + the root-cause/follow-ups scaffold); the provenance lands as a system event and the durable tie becomes a `RecordLink`. It is then **hand-edited** in the UI. Seeding over the *union* of several linked records, and **AI-drafting**, are deferred layers (Watch has no live LLM wired yet).
5. **Human-readable numbers** per type — `INC-0142` / `PRB-0007` / `RCA-0003` — from a per-prefix monotonic counter. Incident gains a `number` via an **additive** migration + backfill (engine untouched).
6. **Check stays a probe, untouched** — a subject+verdict, not a ticket; it participates only by being linked. A validated check that warrants an incident goes through the existing `create_incident_idempotent` **service call** (loose coupling), not a hard FK. *As built:* the link UI resolves targets by **human number** (INC-/PRB-/RCA-), and Check has none yet, so a Check is a valid `RecordLink` target programmatically but **not yet reachable from the add-link form** — "linkable-later," pending a Check number or an id-based picker.
7. **Shared `/ui` record-detail shell** — timeline + work-notes + links panel — rendered by all record types; per-type list views.

**Consequences.**
- *Gain:* the ServiceNow "flavors of one object" *behavior* (shared timeline/work-notes, uniform linking, one detail UI) with **2 thin models + 1 link table + 1 timeline migration** — no sprawl, and Incident keeps its relational strengths (SLA queries, tier filters, dedupe constraint) intact.
- *Cost / caveat:* GFK targets trade away FK-level integrity + cascade niceties (mitigate with indexes and explicit cleanup); the per-prefix number counter needs concurrency care (atomic increment / `select_for_update`, cross-db for the sqlite test path). A true MTI `Record` base is **deferred** — the shared surface can be collapsed under one base later, cheaper once its shape is proven than guessed now.
- *Guardrail:* build in gated clusters (timeline→GFK, Problem, RCA, RecordLink) each at ≥90% coverage + green Sonar; Transition remains the append-only incident audit; escalation/SLA remain incident-only by construction.

**As built (clusters 1–4 complete).** Migrations: `0013` TimelineEvent→GFK (backfill, zero loss), `0014` RecordCounter + Incident.number + Problem, `0015` INC- backfill (oldest-first), `0016` Rca, `0017` RecordLink. Numbering is `RecordCounter` (per-prefix) + `numbering.next_number()` via `select_for_update` (a no-op lock on sqlite, real on Postgres); models assign on `save()`, and intake assigns explicitly because `bulk_create` skips `save()`. Services: `timeline`/`add_note`/`post_system_event`/`post_ai_event` take a record; `seed_rca`, `record_for_number`, `link_records`, `links_for`, `unlink`. UI: per-type list/detail plus one shared `_links.html` block on incident/problem/RCA details; nav gains Problems + RCAs. The MTI `Record` base remains deferred as planned.

---

## ADR-032 — Two delivery paths, two guarantees: the production pipeline vs. the local lifecycle scripts
**Status:** Accepted · *Records the boundary surfaced by the 2026-07-07 build-mode incident · Refines ADR-020 (the cross-account pipeline) and the CLAUDE.md ACTIVE-BUILD-MODE operating note*

**Context.** The AWS estate is reachable **two ways**, and a full day of "about as disastrous as it can be" churn (2026-07-07) came from conflating them. **Path A — the production delivery pipeline** (GitHub Actions → CodePipeline → CodeBuild → cross-account CodeDeploy, ADR-020): short-lived OIDC creds, least-privilege roles (`watch-ci-*`, `watch-prod-deploy`), plan-before-apply, **build-once/promote-by-digest** (ADR-017), a prod-approval gate. **Path B — the local lifecycle scripts** (`scripts/{create,teardown,nuke,doctor,db,deploy-frontend}.sh` behind `make` targets): a human running **bootstrap admin creds** to create/destroy the *whole estate* almost daily for build velocity (ADR-019/020's disposable estate; ~$10/day, torn down nightly). Everything that went wrong that day — a `teardown` that ran as the **management** identity because `WATCH_*_ACCOUNT_ID` weren't loaded, a silent `brew` bump to OpenTofu **1.12** whose resource-identity check broke cross-account *destroy*, partial-apply **orphans** that billed — happened **entirely in Path B**, and **none of it touched production traffic**, which changes *only* through Path A. But it *felt* like an indictment of production reliability. It wasn't: the two paths have different jobs and, deliberately, **different guarantees**. This ADR draws the line so "are the scripts reliable?" and "is production reliable?" stop being the same question.

**Decision.**
1. **Name and separate the two paths.** **Path A is the mechanism of record for any change that reaches production traffic** — app code (promoted by digest, ADR-017) and, in the target discipline, infra (the `terragrunt-plan`/`terragrunt-apply` OIDC workflows). It optimizes for **correctness / auditability / reversibility over speed**: reviewed, least-privileged, gated. **Path B is a build-velocity tool** — whole-estate stand-up/teardown, human-operated, optimizing for **speed and directness**. It is **not** the production change mechanism.
2. **Different guarantees, on purpose — Path B is not *unsafe*, it is *differently safe*.** Its floor is held by **fail-fast guardrails** (`lib/preflight.sh` #43 — abort before any mutation on a bad AWS identity / missing-malformed member account ids / missing Cloudflare token; `lib/tofu.sh` #46 — refuse a drifted toolchain), **verification** (`doctor.sh` #44 cross-account orphan+ghost drift; `sweep.sh`), and a **reviewed force-clean with a PERSIST allowlist** (`nuke.sh` #45, typed-target confirmation). These kill the *catastrophic* failure modes (wrong account, drifted toolchain, silent orphans) without pretending to be Path A's review + gating.
3. **Boundary rule — what each path may touch.** **Production app changes flow ONLY through Path A** — never a human `deploy`/`db.sh` promoting code straight to prod ECS outside the pipeline's digest + prod-approval gate. **Estate lifecycle** (stand up / tear down infra) is Path B's job **during ACTIVE BUILD MODE** — the explicit CLAUDE.md exception where the human applies directly with bootstrap creds. The **production target discipline** is that even infra flows through the OIDC plan/apply workflows and Claude is **read-only** (verify-only) against a live prod estate. **Build-mode direct-apply is a time-boxed exception, not the steady state.**
4. **Reliability is measured per path.** Production reliability rests on **Path A + IaC + gates**, which the 2026-07-07 incident never touched — so its guarantees stand. Path B's reliability was genuinely low that day; #43–#46 raised its floor, but it **remains a build tool**, not a production safeguard. Don't answer a prod-reliability question by pointing at Path B, or vice versa.
5. **The foundation is sacred to both.** The PERSIST set — tf-state backend (`watch-tfstate-*` / `watch-tflocks`), the ECR repo + `:bootstrap` image, ACM certs, the `watch-ci-*` / `watch-prod-deploy` IAM identities, `org`/`account`/`github` — is the shared substrate **Path A depends on** and **Path B must never destroy**. `nuke.sh` encodes it as an explicit allowlist; `teardown.sh` keeps it by default.

**Consequences.**
- *Gain:* the scary day is correctly scoped — a **build-tool** reliability problem, fixed **in-tool**, with production delivery (Path A) untouched and intact. Future "are we safe for prod?" questions have a crisp answer: **prod rides Path A; judge Path A.**
- *Cost / caveat:* two paths = two things to keep honest. Path B's standing **admin creds** are a real risk (mitigated: build-mode only, read-only `watch-ro` for verify, nightly teardown). The build-mode **direct-apply exception must stay time-boxed** or it quietly *becomes* the prod discipline it is meant to be an exception to. **Toolchain drift between the paths** is the exact trap that bit us — closed by **single-sourcing the tofu pin** (`.opentofu-version`, #46) across the scripts **and** CI (`terragrunt-{plan,apply}.yml` now read the file instead of hardcoding a version).
- *Guardrail:* every new lifecycle script sources `lib/preflight.sh` (fail-fast) and `lib/tofu.sh` (pinned toolchain); destructive ones carry a typed confirmation + the PERSIST allowlist; `make doctor` is the cross-account drift check run **after** any teardown/nuke; production app promotion stays **digest-based through the pipeline** (ADR-017); cross-account promote stays ADR-020.

**As built.** Guardrails landed 2026-07-07: `da53e8a` (`lib/preflight.sh` + `lib/tofu.sh` version assertion, wired into create/teardown), `56336cc` (`doctor.sh`/`nuke.sh` + `make doctor`/`nuke`/`tofu-pin`), `5aaab5a` (CI single-sources the tofu pin off `.opentofu-version`). Documented in `platform/scripts/README.md`. This ADR records an already-resolved understanding, not an open question — no `watch-v1-spec.md` change (it governs the v1 feature slice, not the delivery process).

---

## ADR-033 — AI-drafted RCA via Amazon Bedrock (Claude Sonnet), flag-gated
**Status:** Accepted · *Realizes the deferred AI-draft layer of ADR-021 (§6) / ADR-031 (§4); deviates from their "Anthropic API" sketch to Bedrock*
*(Draft flow superseded by ADR-071: `rca.draft(case)` writes per-section proposals.)*

*(1.0 audit: resolved by ADR-069/071; see ADR-031's note.)*

**Context.** ADR-021 (§6) and ADR-031 (§4) both earmarked an **AI-drafted RCA** as the immediate follow-up to the assembly work: `services.rca_markdown(incident)` already renders an incident's annotated timeline to clean, reviewable Markdown, and both ADRs said an LLM should draft the narrative sections (summary / root cause / contributing factors / follow-ups) from **that same text**, **behind `flags.is_enabled`** (ADR-003), with the human still owning the final document. The deferred layer is now being built. Two things were left open: **which model provider**, and **how it fits the runtime's audit/credential boundary**. The original ADRs sketched the **Anthropic API**; the model chosen is **Claude Sonnet** (a good fit — strong writing, fast, cheap enough for on-demand drafting).

**Decision.**
1. **Provider is Amazon Bedrock, not the Anthropic API — the recorded deviation.** The draft call goes through boto3 `bedrock-runtime` (Converse API) against an on-account Claude Sonnet model/inference-profile. *Why the deviation:* the model call then lives **inside the same account boundary as the rest of the runtime** — IAM-authorized (the app task role gets `bedrock:InvokeModel`, no third-party API key in Secrets Manager), Bedrock request logging + CloudWatch, and the same VPC/egress posture — i.e. the ADR-004 audit surface, not a new outbound dependency on a vendor API with a long-lived key. Trade-off: it binds RCA drafting to Bedrock model availability/quotas in-region and requires **Bedrock model access to be granted per account** (a manual console step, in the same family as the CloudFront verification hold). Swapping providers later is a one-module change (`incidents/bedrock.py`) behind the same flag + service seam.
2. **Model id is configuration, not code.** `BEDROCK_MODEL_ID` (default a Sonnet inference profile), `BEDROCK_REGION`, `BEDROCK_MAX_TOKENS` are Django settings/env — because the exact Sonnet id and what's access-granted vary per account/region, and we want to bump Sonnet versions without a code change.
3. **Flag-gated, both branches tested (ADR-003).** `rca_ai_draft` gates the whole path: the UI hides the "✨ AI draft" control and the `rca_ai_draft` view returns 403 when off. Default **off** in the cloud (opt-in via the AppConfig profile); **on** in the local flags file so `make dev` can demo it.
4. **The draft consumes the assembly and *replaces* the document.** `services.draft_rca(rca)` sends the RCA's current `document` (the `rca_markdown` assembly on a fresh seed) to the model and overwrites the document with the returned Markdown — a **reviewable starting point the human then edits/finalises**, never an auto-published RCA. Provenance (model id + actor) lands as a system timeline event; the RCA lifecycle (`draft→in_review→final`) and human ownership are unchanged. A confirm guards the destructive overwrite.
5. **Local/test parity without AWS.** `BEDROCK_LOCAL_MODE` (default on locally + in hermetic tests) short-circuits the AWS call and returns a **clearly-labelled deterministic stub** that carries the source assembly through — so `make dev` and units exercise the full view→service→client path with no Bedrock credentials or access. Real calls only happen with the flag on **and** local mode off (the deployed default). This mirrors `ESCALATION_LOCAL_MODE` (ADR-001).
6. **Failures degrade, never 500.** Any Bedrock error (access-not-granted, throttle, malformed/empty completion) becomes a `bedrock.DraftError`; the view catches it and flashes "AI draft failed: …", leaving the existing document untouched. Model access simply not being granted yet is thus a soft, visible failure, not an outage.

**Consequences.**
- *Gain:* the deferred AI-draft layer ships **inside the existing audit/IAM boundary** (no vendor API key, no new egress secret), behind the same flag + `services`/`bedrock` seam the ADRs anticipated; both flag branches and both Bedrock modes are unit-tested; drafting stays advisory (human owns `final`).
- *Cost / caveat:* a hard dependency on **Bedrock model access being granted per account** (manual, and a likely first-drift point on a fresh estate — hence the soft-fail); model id/version is now an env knob to keep current; the overwrite-on-draft is deliberately destructive (mitigated by the confirm + the deterministic re-seed path). Cross-account/region Sonnet availability is an operational assumption, not a guarantee.
- *Guardrail:* provider stays swappable behind `incidents/bedrock.py` + `services.draft_rca` + the `rca_ai_draft` flag; secrets/keys never inline (there are none — IAM only); ≥90% coverage + green Sonar; the app task role's `bedrock:InvokeModel` is least-privilege in `platform` IaC (Path A / ADR-032), not a bootstrap grant.

**As built.** `incidents/bedrock.py` (Converse client + local stub + `DraftError`), `services.draft_rca` + `RCA_AI_FLAG`, `BEDROCK_*` settings, the `rca_ai_draft` flag (on in `local/flags`), the `ui:rca_ai_draft` view/URL + flag-gated button on `rca_detail.html`, and `bedrock:InvokeModel` on the app task role in `platform`. Bedrock model access must be enabled in-console per account before the deployed (flag-on, local-mode-off) path works. `watch-v1-spec.md` §… ADR-021 line updated to name Bedrock. Tests: `test_bedrock.py` + AI-draft cases in `test_rca.py` (both flag branches, both Bedrock modes, failure path). *Superseded in part by **ADR-034**, which generalized this single Bedrock module into a provider seam and replaced `BEDROCK_LOCAL_MODE` with `RCA_AI_PROVIDER=stub`.*

---

## ADR-034 — Pluggable AI-RCA provider: local models via Conduct alongside Bedrock
**Status:** Accepted · *Refines ADR-033; resolves watch#41 (spec-gap). Generalizes the single Bedrock module into a provider seam.*
*(The `services.draft_rca` call site is superseded by ADR-071's `rca.draft`; the provider seam stands.)*

**Context.** ADR-033 shipped AI-drafted RCA against **one** backend, Amazon Bedrock, gated by `BEDROCK_LOCAL_MODE` (real vs. a local stub). Two forces then converged: (1) Bedrock is **inert until Anthropic use-case approval + a per-account model-access grant** (watch#40) — so we couldn't actually iterate on AI-RCA; and (2) a sister project, **`conduct`**, already fronts a fleet of **local models** (Ollama) behind a tiered routing API. ADR-033's own guardrail anticipated this: "provider stays swappable behind `incidents/bedrock.py` + `services.draft_rca` + the flag." watch#41 is to realize that: draft locally through Conduct **now**, keep Bedrock for the cloud, and make the backend a config choice.

**Decision.**
1. **A provider seam owns the choice and the prompt (`incidents/rca_ai.py`).** `draft(source_markdown) -> DraftResult(text, provider, model)` dispatches on `RCA_AI_PROVIDER ∈ {stub, bedrock, conduct}`. `stub` is a deterministic, marked, no-network draft (the default, and what hermetic tests use); `bedrock` is ADR-033's Converse path; `conduct` is the new local backend. Provider modules are imported lazily so the seam carries no boto3/requests cost and there's no import cycle.
2. **One instruction prompt, owned by Watch, handed byte-identical to every backend.** `rca_ai.SYSTEM_PROMPT` is the single source of truth — Bedrock puts it in the Converse `system` block, Conduct in `system_prompt`. **Conduct's `watch` task types intentionally store no server-side prompt** (a provided `system_prompt` overrides Conduct's own library), so the instruction can't drift between backends and doesn't change when Watch moves to Bedrock. (Rejected alternative: seed per-tier prompts into Conduct — reintroduces exactly this drift.)
3. **Conduct is the local-dev backend; Bedrock is the cloud backend.** Conduct is reached over a **synchronous** HTTP call (`POST {CONDUCT_BASE_URL}/jobs`, Bearer key) — its primaries are pinned resident, so the job runs inline and returns the draft in the response (no async job/poll). Incident tier → Conduct `task_type` (a `CONDUCT_TASK_TYPE` knob, default `tier_2`). Conduct is **unreachable from the cloud**, so the deployed task sets `RCA_AI_PROVIDER=bedrock`; `make dev` sets `conduct`.
4. **Provenance names the model that actually ran.** `DraftResult.model` is Conduct's reported `model_used` (e.g. `gemma4:e4b`) or the Bedrock model id; the timeline event reads "AI-drafted via `<provider>` (`<model>`)". No more assuming the configured model equals the model that ran.
5. **Soft-fail is uniform across providers.** Every backend raises `rca_ai.DraftError` on any failure (unreachable / unauthorized / non-2xx / `status != complete` / empty); the view flashes it and leaves the document untouched — same contract ADR-033 established, now provider-agnostic. `BEDROCK_LOCAL_MODE` is **removed**, folded into `RCA_AI_PROVIDER=stub`.
6. **Secrets stay in the right place.** `CONDUCT_API_KEY` lives in gitignored `.env` locally (placeholder in `.env.example`); if Conduct were ever used from a deployed env it'd come from SSM/Secrets Manager, never inline. Host-side `make dev` reaches Conduct at `localhost:8000` (a `HOSTENV` rewrite, exactly like `POSTGRES_HOST`/`VALKEY_URL`); `.env` keeps `host.docker.internal` as the canonical in-compose value.

**Consequences.**
- *Gain:* AI-RCA is **iterable locally today** — no AWS, no model-access wait — while the cloud path stays Bedrock; the backend is a one-line config flip; Conduct's background **shadow model** gives a free eval/comparison flywheel; provenance is now truthful about the model used.
- *Cost / caveat:* two live backends to keep working; Conduct is a **local-dev dependency** (down ⇒ soft-fail, by design); the tier→task_type mapping is a coarse default (`tier_2`) not yet derived from a linked incident's real tier — a fair follow-up. The prompt living in Watch means a Conduct-side prompt-library improvement wouldn't apply unless we chose to move ownership (we deliberately didn't).
- *Guardrail:* one prompt source (`rca_ai.SYSTEM_PROMPT`); uniform `DraftError` soft-fail; provider swap stays behind `rca_ai.draft` + the `rca_ai_draft` flag; Conduct key never inline; ≥90% coverage + green Sonar; cloud stays `bedrock` (Path A / ADR-032).

**As built.** `incidents/rca_ai.py` (seam + `SYSTEM_PROMPT` + `DraftResult` + stub), `incidents/conduct.py` (sync HTTP provider), `incidents/bedrock.py` refactored to `draft(system_prompt, source) -> DraftResult`; `services.draft_rca` provenance names provider+model; `RCA_AI_PROVIDER` + `CONDUCT_*` settings (`.env`/`.env.example` set `conduct`, `Makefile` HOSTENV rewrites the URL to localhost); `platform` task env `RCA_AI_PROVIDER=bedrock`. Verified end-to-end in the browser: a real `gemma4:e4b` draft via Conduct, and the address-mismatch soft-fail before the `HOSTENV` fix. Tests: `test_rca_ai.py`, `test_conduct.py`, refactored `test_bedrock.py`, updated AI-draft cases in `test_rca.py`.

---

## ADR-035 — Operating modes: highway / race as audited system state (stubbed to highway)
**Status:** Accepted · *Resolves watch#42 (spec-gap). Grounds the auto-shop operations manual's modality system ("Highway Mode, Race Mode", davestanton.com 2026-06-05) in the domain model.*
*(§3 superseded by ADR-053: T2 or T3 switches the mode from the UI, API, MCP and `wt`.)*

**Context.** The operations manual watch implements defines two operating postures: **highway mode** (default — systems assumed healthy until an alert fires) and **race mode** (release / high-risk windows — healthy must be *proven*; a declared start, an actor, and a declared all-clear; tighter response SLAs). Automated triage decisions (ADR-036) must differ by mode — the first concrete divergence is the false-positive gate (auto-resolve in highway, require human confirm in race). The question was how mode is represented. A feature flag (ADR-003) was considered and rejected: flags are **rollout control** (which code paths are live), while mode is **audited operational domain state** — who declared race mode, why, when it started, when the all-clear came. Conflating them would bury an accountability-bearing operational act in configuration.

**Decision.**
1. **Mode is a domain model with history, not a flag.** An append-only `OperatingModeWindow` row per declared window: `mode` (`highway | race`), `actor`, `reason`, `started_at`, `ended_at` (null = current). `current_mode()` in services resolves the active window and **defaults to `highway`** when none is open — highway is the ambient state and needs no row; race is the exception that must be declared.
2. **Every automated decision function takes mode as a parameter from day one.** The triage disposition function (ADR-036) is `dispose(classification, verdict, mode)` even while only highway behavior exists — race-mode divergence later is a code change inside a function that already receives the input, not a plumbing change through every call site.
3. **v1 is a stub: highway-only behavior, admin-only toggle.** The model, service, and parameter threading ship now; the only UI is Django admin (open/close a race window). Race-mode *behaviors* (human-confirm gate, tightened response expectations, race-mode surfacing in `/ui/`) are explicitly deferred until the triage loop has run in highway mode.
4. **Mode changes are auditable events.** Opening/closing a race window emits a timeline-style event (ADR-021 stream) so incidents active during a race window can be correlated with it later — the manual's "declared start and all-clear" made queryable.

**Consequences.**
- *Gain:* the modality system exists structurally before any behavior depends on it, so race-mode logic lands as small diffs; mode declarations carry actor + reason, matching the manual's accountability posture; no flag misuse.
- *Cost / caveat:* a table and service for behavior that is initially constant (`highway`); the admin-only toggle means race mode is invisible to the working surface until a later slice; overlapping-window discipline is by convention (service returns the latest open window) rather than a DB exclusion constraint — acceptable at current scale.
- *Guardrail:* `current_mode()` is the single read path — no direct `OperatingModeWindow` queries in decision code; mode never gates code *rollout* (that stays ADR-003 flags); ≥90% coverage including both mode branches of any function that takes it.

**As built.** `incidents/modes.py` (`current_mode` / idempotent `open_race_window` / `close_race_window`), `OperatingModeWindow` (migration 0018), admin registration (the v1 toggle), `mode.race.{opened,closed}` outbound events. Tests: `test_modes.py`; the race branch of `triage.dispose` is covered in `test_triage.py` and verified live — with a race window open, a false-positive verdict recorded `no_action [race]` and INC-0040 stayed OPEN for a human.

---

## ADR-036 — Check→incident bridge (T0) + T1 triage assistant: AI classifies, code disposes
**Status:** Accepted · *Resolves watch#43 (spec-gap). First slice of the operations manual's AI Assistant Stack; builds on ADR-022 (Session Check), ADR-009 (idempotent intake), ADR-031 (RecordLink), ADR-034 (pluggable AI provider), ADR-035 (mode).*
*(Historical as-built names here predate ADR-069/072.)*

**Context.** The manual's Tier 1 assistant "runs every 5 minutes; narrow decision surface: is anything wrong right now?" — and its escalation policy makes the AI a **resource to exhaust before escalating**. Watch already has the sensing half: `SessionCheck` (ADR-022) queries the trace store for error spans and records `clean | errors_found:N | indeterminate`. What's missing is the acting half: nothing turns a failing check into an incident, and nothing triages the resulting incident against telemetry to decide *false positive or real*. Design discussion (2026-07-11, watch#43) settled four axes: reuse the existing intake (no new endpoint); a two-dimensional classification taxonomy; a strict AI/code boundary; and a deliberately minimal v1 disposition.

**Decision.**
1. **T0 bridge — deterministic, no AI.** When a check finishes with `errors_found` (the `check.completed` seam in `incidents/checks.py`), flag-gated automation (`check_incident_bridge`, ADR-003) opens an incident through the **existing idempotent intake** (ADR-009). The **dedupe key derives from the check subject, not the run**: `check:{subject_kind}:{subject_hash}` — a flapping subject re-firing while its incident is OPEN is an ON-CONFLICT no-op, not an incident flood; a re-fire after RESOLVED opens a new incident (existing partial-unique semantics, unchanged). Provenance is a `RecordLink` (ADR-031) with a **new `created_from` kind**: *incident* `created_from` *check* — the check found the problem; `caused_by` would misstate it. Subsequent failing runs of the same subject link themselves to the open incident as corroborating evidence.
2. **Classification taxonomy — two dimensions, six cells.** `responsibility` ∈ `CLIENT | INTERNAL | VENDOR` (whose problem: the customer's side / our code+infra / a third-party dependency — "vendor" over "external" because the client is also external to us) × `fault_domain` ∈ `ENVIRONMENT | SOFTWARE` (what kind). Alongside: `verdict` ∈ `REAL | FALSE_POSITIVE | UNDETERMINED` and `disposition` (the chosen action). Classification lives on an append-only **`TriageDecision`** record — `incident`, `actor` (`system:t1-assistant` or a human), the two dimensions, verdict, confidence, rationale, an evidence snapshot (what telemetry was consulted), disposition, `created_at` — with the latest classification denormalized onto the incident for display. The append-only trail is the substrate for the manual's **escalation-correctness audit**: every automated decision, including "did nothing", is a gradeable row (false positives *and* the invisible false negatives).
3. **AI classifies, code disposes — the boundary.** The T1 assistant (provider seam `incidents/triage_ai.py`, mirroring ADR-034: `stub | bedrock | conduct`, one watch-owned prompt, uniform soft-fail error) receives the incident + linked check + error spans + trace context and returns **only** `(responsibility, fault_domain, verdict, confidence, rationale)`. Disposition is a **pure deterministic function** `dispose(classification, verdict, mode)` in services — the switch cases live in tested Python, never in a prompt. This extends ADR-001/010's "ASL orchestrates, Python decides": *AI advises, Python decides*. The assistant writes nothing; its output flows into the same idempotent service layer as every other actor.
4. **v1 disposition is a minimal false-positive gate.** In highway mode: `FALSE_POSITIVE` → auto-resolve the incident (system actor, reason `false_positive`, normal `SendTaskSuccess(outcome=resolve)` path — no zombie timer, ADR-007 untouched) with the TriageDecision as the audit record. `REAL` and `UNDETERMINED` → **no action**: the classification attaches as advisory metadata for the humans and the incident rides the existing SLA/escalation engine unchanged. Cell-specific actions for the six-cell matrix (park a vendor outage, notify a client) are explicitly deferred until real decisions have been observed. In race mode (ADR-035, deferred behavior) the same `FALSE_POSITIVE` verdict will require a human confirm instead of auto-resolving — the first mode-divergent branch of `dispose()`.
5. **Failure posture mirrors the check's own.** Assistant unreachable / malformed output / provider error ⇒ `TriageError` soft-fail: the incident stays OPEN and untriaged, an event records the failure, the SLA clock keeps running toward auto-escalation — the deterministic engine is the backstop, never the AI. An `indeterminate` check never bridges (only `errors_found` does), preserving ADR-022's "never a false clean" discipline in the opposite direction: never an incident from a non-answer.
6. **Synthetic data is the development fuel.** Hermetic units use the stub triage provider + a stubbed trace store (configurable error spans). A seed/management-command path emits real OTLP spans to the local Watchtower so `make dev` exercises check → bridge → triage → auto-resolve end-to-end against real Tempo queries. Both branches of the bridge flag and every verdict path are unit-tested (ADR-003 discipline).

**Consequences.**
- *Gain:* the full sensing→acting loop of the manual's T1 assistant, with the AI held to an advisory contract that keeps every action reproducible from its audit row; alert-fatigue reduction starts working (flapping subjects dedupe; false positives self-close, audited); the correctness-audit KPI has data from day one; provider flexibility (local conduct now, Bedrock in cloud) is inherited rather than rebuilt.
- *Cost / caveat:* auto-resolve trusts the assistant's `FALSE_POSITIVE` in highway mode — a wrong verdict closes a real incident (mitigated: the audit row + timeline event make it visible and gradeable, a re-fire after RESOLVED opens a fresh incident by design, and race mode will gate on a human); classification quality is bounded by what the stub/local models can see in the evidence snapshot; the six-cell matrix records more than it acts on in v1.
- *Guardrail:* the assistant never mutates state — all writes go through services with the ADR-007/010 invariants (single transition writer, idempotent "act if still applicable"); `dispose()` stays pure and fully covered including the mode parameter; the bridge stays behind its flag with both branches tested; dedupe-key format `check:{subject_kind}:{subject_hash}` is a compatibility contract (changing it re-floods); ≥90% coverage + green Sonar.

**As built.** `incidents/triage.py` (`bridge_check` / pure `dispose` / `run_triage` / evidence renderer+snapshot), `incidents/triage_ai.py` (seam + `SYSTEM_PROMPT` + stub heuristic + strict-JSON `_parse`, reusing the existing `bedrock.draft`/`conduct.draft` clients), `TriageDecision` + `LinkKind.CREATED_FROM` + `Incident.triage_*` denormalized fields (migration 0018), `intake.create_incident_idempotent(dedupe_key=…)` override, the `_bridge` hook in `checks._finish` (guarded — never breaks check completion), `TRIAGE_AI_PROVIDER` setting, `check_incident_bridge` flag (on in `local/flags`), admin (TriageDecision read-only/append-only), and `manage.py seed_check_demo` (§6's synthetic fuel: hand-built OTLP-JSON POST to Alloy, then a real check with ingest-lag retries). **Two recorded deviations/nuances:** (1) v1 `dispose(verdict, mode)` omits the classification params until cell-specific actions land (they were dead weight — Sonar S1172); (2) building the loop exposed a latent ADR-026 gap — Tempo's search API returns only queried attributes, so `parse_search` never actually saw `name`/`http.status_code`; the TraceQL now appends `| select(span.http.status_code, name)`. Verified live against real Tempo (`make dev` + Watchtower): INC-0037 false positive auto-resolved `[highway]`, INC-0039 real (503s) stayed OPEN at T1 riding the SLA engine, INC-0040 false positive stayed OPEN `[race]`. Tests: `test_triage.py`, `test_triage_ai.py`, `test_modes.py`, updated `test_trace_store_vendors.py`.

---

## ADR-037 — Declarative triage routing matrix: one YAML document classifies and disposes
**Status:** Accepted · *Resolves watch#44 (spec-gap). Refines ADR-036 (moves classification's front door from the AI stub to a deterministic matrix and fills the race-mode disposition column, realizing ADR-035's deferred behaviors).*

**Context.** ADR-036 shipped triage with the AI assistant as the classifier and a minimal `dispose(verdict, mode)`. Design discussion (2026-07-11, watch#44) recognized that **HTTP status codes — plus span kind — deterministically yield `responsibility × fault_domain` for most evidence**: a 500 on our surface is internal/software, a 502/503/504 is internal/environment, 4xx is client-side, and an error on an *outbound* (`kind=client`) span points at the party we called. That mapping "routes a lot" without any model call. It also surfaced the first cell-specific race behavior: an internal fault during a release window is a presumed **escaped defect** and should not wait on T1 or the SLA clock. The policy needed a home that humans read and code executes — one artifact, no drift.

**Decision.**
1. **One YAML document is the policy (`backend/triage-matrix.yaml`).** Humans review it in PRs; `incidents/routing_matrix.py` loads and hard-validates it at first use (unknown cells, missing modes, uncovered verdicts, or unknown actions are startup defects, not runtime surprises); unit tests load the **shipped** artifact, so the checked-in document is exactly what runs. Path via `TRIAGE_MATRIX_PATH`; ships in the image (`backend/` COPY).
2. **Mapping A — classification, ordered first-match per span, mode-independent.** Origin: `third_party` when span kind is `client` (an outbound call — the failure surface is the callee), else `ours`. Rules: third-party 4xx → vendor/software, other third-party errors → vendor/environment; our 500 → internal/software; our 502/503/504 and no-status errors (DNS/conn/timeout) → internal/environment; 4xx → client/software; 401/403/429 → client/environment. Mixed evidence aggregates to the worst matched cell by an explicit **precedence** list (internal/software first). *Caveat (recorded):* kind-only origin reads internal service-to-service client spans as vendor; the v1 backend is a monolith, and a service allowlist is the future fix.
3. **The AI is the fallback, not the front door.** Evidence matching no rule (e.g. a bare 418) is the assistant's cue (`triage_ai`, unchanged contract); most incidents now triage with zero model calls — faster, cheaper, reproducible. `TriageDecision.provider` records `matrix` (confidence 1.0) vs the AI provider, so the audit trail says which path classified.
4. **A matrix match is always verdict `real` — the stub's 4xx→false-positive heuristic is retired.** Client 4xx noise is *someone's* real errors: now client/software, advisory, incident stays open. `false_positive` can only come from the AI fallback weighing ambiguous evidence (and future explicit noise rules). This deliberately changes ADR-036's demo behavior: 404 storms no longer self-close.
5. **Mapping B — disposition `(verdict × cell × mode)`, race column filled on one principle: race tightens the internal cells.** internal/software AND internal/environment × real × race → **auto-escalate T1→T2** (escaped defect / deploy-induced fault; T2 owns the release watch and rollback threshold — the manual's race posture). Vendor/client cells don't change because *we* shipped → stay T1. false_positive: auto-resolve (highway) / human-confirm (race — ADR-035's deferred behavior, now real). undetermined: no action in both modes (escalating "we don't know" is the nervous escalation the manual prohibits). Auto-escalate rides the same idempotent engine path as SLA timeouts (`send_outcome(ESCALATE)` + local-mode `services.escalate`, actor `system:t1-assistant`, reason names the policy).
6. **`dispose()` moves into the matrix module** as a pure `(responsibility, fault_domain, verdict, mode)` table lookup — the classification params rejoin the signature exactly as ADR-036's as-built note anticipated. `triage_ai`'s remaining stub heuristic only matters for unmatched evidence.

**Consequences.**
- *Gain:* policy is legible, diffable, and exhaustively validated in one place; all mode-divergent behavior lives in one table instead of scattered conditionals; deterministic classification makes most triage free and reproducible while the AI earns its keep on genuinely ambiguous evidence; the race column realizes the manual's "healthy must be proven" posture concretely.
- *Cost / caveat:* a YAML loader + PyYAML dep and one more validation surface; kind-only origin misreads internal S2S calls as vendor (monolith today, allowlist later); retiring the 4xx→FP heuristic means 404 noise now accumulates open advisory incidents (watch real volume; add explicit noise rules or rate-based refinements if it's loud); rules are ordered — a careless insertion can shadow a later rule (mitigated by per-rule tests on the shipped artifact).
- *Guardrail:* the matrix classifies REAL only — false positives require the AI's judgment; disposition actions stay within the engine's idempotent service paths (never a direct write); every rule and every disposition cell of the SHIPPED yaml is unit-tested; validation is hard-fail; ≥90% coverage + green Sonar.

**As built.** `backend/triage-matrix.yaml` (the document), `incidents/routing_matrix.py` (load/validate/classify/dispose + `set_matrix_for_tests` seam), `triage.run_triage` matrix-first with AI fallback and the `auto_escalate` apply path, `TriageDisposition.AUTO_ESCALATE`, `ErrorSpan.kind` (migration 0019) populated via TraceQL `select(span.http.status_code, name, kind)`, `TRIAGE_MATRIX_PATH` setting, PyYAML dep, `seed_check_demo` grew `--client-noise`/`--vendor` scenarios (default is now our-500s; `--false-positive` emits 418s to exercise the fallback). Verified live against Watchtower Tempo: INC-0043 internal/software advisory (highway), INC-0044 vendor/environment from outbound client-kind spans, INC-0045 client/software advisory, INC-0046 unmatched→AI fallback→false positive auto-resolved, and **INC-0047 auto-escalated T1→T2 by race-mode policy with zero AI calls**. Tests: `test_routing_matrix.py` (shipped-artifact rules, precedence, dispositions, validation), reworked `test_triage.py`, updated `test_trace_store_vendors.py`.

---

## ADR-038 — Watch as an MCP server: uniform tools, server-side tier authz, OAuth + derived key
**Status:** Accepted · *Resolves watch#45 (spec-gap). Models the tool surface on conduct's MCP server; realizes the manual's "work the problem with your assistant" by making watch itself the assistant's tool.*
*(Tool surface superseded by ADR-068; the mode tools by ADR-053 (`switch_mode`, T2 or T3).)*
*(2026-12-21: moved to `mcp` 2.x (`MCPServer`), unpinned (`mcp>=2.4`) while building. It serves the 2026-07-28 revision (`server/discover`, stateless) and legacy `initialize` clients from one endpoint; both verified live. 2.x hides an exception's message unless it is a `ToolError`, so the tool wrapper re-raises ValueError, PermissionError and LookupError as `ToolError` (the instructive denials stay visible) and leaves anything unexpected hidden. The OpenTelemetry train moved with it (`LoggingHandler` now comes from `opentelemetry-instrumentation-logging`).)*

**Context.** AI assistants should operate watch the way humans do — from Claude Code/Desktop and as a claude.ai custom connector (conduct's deployment shape: local process behind a tunnel). The design question was role handling: different tool lists per role, or one surface? Watch's own model answers it: capability is **per-incident, per-call** (tier-or-higher against the incident's *current* tier, ADR-008) — a property listing-time filtering cannot express. `/ui/settings` (ADR-029/030/013) already surfaces the ops key + ntfy topics; it needed the MCP connection config. Conduct's OAuth exists because claude.ai connectors require OAuth; Dave chose OAuth from day one over bearer-first.

**Decision.**
1. **Uniform tool surface; the server decides per call.** Nine tools (`list_incidents`, `get_incident`, `get_operating_mode`, `acknowledge`, `escalate`, `resolve`, `run_session_check`, `open_race_window`, `close_race_window`) listed identically for every user. Mutations resolve the bearer to a Django user and run the SAME `permissions.can_act_on` + `services`/`send_outcome` paths as the web UI, with **instructive denials** ("requires T2-or-higher; you hold T1"). Mode changes are T3-gated in the tool body — same tools, different powers. Actions are attributed to the human: MCP transitions are indistinguishable from web-UI ones in the audit trail.
2. **Two bearer forms, one principal type (the user).** (a) A **second derived key** `wm_<id>_<hmac>` (ADR-029/030 keyring, purpose-namespaced HMAC): the ops-ingest `wk_` key stays ingest-only — keys pasted into CI never gain incident-action powers — and one rotate rolls both. (b) **OAuth access tokens** from a hand-rolled minimal AS ported from conduct (`incidents/oauth.py`): auth-code + mandatory PKCE S256 + rotating refresh, hashes-only storage, manual client registration (`create_oauth_client`, no DCR), client deactivation as the token kill switch. **The watch delta from conduct: codes/tokens bind to the approving USER** (consent = the signed-in Django session user approving for themselves), not a client app.
3. **Hosting: separate process, same image** (ADR-025/032): `manage.py mcp` runs FastMCP (stateless streamable HTTP) under uvicorn on :8011. The AS endpoints (discovery, authorize, token) are plain Django views on the app (:8010) where session login lives; the MCP origin serves its own RFC 9728 protected-resource metadata (discovery starts at the resource) pointing at the app as authorization server. Prod WSGI stack untouched; cloud/tunnel exposure is a later platform slice (`MCP_PUBLIC_BASE_URL`/`WATCH_PUBLIC_BASE_URL` knobs exist).
4. **`/ui/settings` gains the "Connect an AI assistant (MCP)" section:** endpoint URL, the `wm_` key, a copy-paste `claude mcp add` command, and the claude.ai OAuth note — alongside the existing API-key/ntfy sections the page already had. Rotate copy now names all three rolled credentials.
5. **Two live-verification findings recorded.** (a) FastMCP executes sync tools inline on the event loop, where Django's ORM refuses to run — the `_tool` decorator registers async wrappers that push sync tool bodies to a worker thread (unit tests call the sync bodies directly; only live verification caught this). (b) Browsers apply the page CSP's `form-action 'self'` to the whole consent-submit chain including the 302 to the client's callback — the consent response extends `form-action` with the validated redirect origin, else Chrome silently blocks the code delivery.

**Consequences.**
- *Gain:* an assistant connected with your key IS you — one authz implementation, one audit trail, no second permission surface to drift; claude.ai connectors work day one (conduct parity); the credential story stays one-rotate-rolls-everything; the model learns the tier rules from denial messages the way humans do.
- *Cost / caveat:* a hand-rolled OAuth AS is security-sensitive surface (mitigated: conduct-proven design, PKCE-mandatory, hashed-at-rest, heavily unit-tested, hotspots reviewed); a second long-running process locally (tmux) and eventually in the task def; claude.ai use needs a public HTTPS URL for BOTH origins (tunnel work, deferred); token TTLs (1h/30d) are fixed constants for now.
- *Guardrail:* tools never bypass `services`/`permissions` (no direct writes); the MCP key never authenticates ingest and vice versa (purpose-namespaced HMAC); raw secrets/codes/tokens are never persisted; token endpoint is csrf_exempt but secret+PKCE-bound (reviewed hotspot); ≥90% coverage + green Sonar.

**As built.** `incidents/mcp_server.py` (FastMCP + `_tool` thread bridge + pure-ASGI bearer gate + RFC 9728 metadata), `incidents/oauth.py` + `oauth_views.py` + consent/error templates + root-URL wiring, `apikeys.mcp_key_for`/`user_for_mcp_key` (purpose-namespaced digests), `OAuthClient`/`OAuthAuthorizationCode`/`OAuthToken` (migration 0020), `manage.py mcp` + `manage.py create_oauth_client`, settings knobs `MCP_PUBLIC_BASE_URL`/`WATCH_PUBLIC_BASE_URL`, deps `mcp`+`uvicorn`, admin registrations, the settings-page MCP section. **Verified live:** 401 carries `WWW-Authenticate` discovery; nine tools listed; t1a's resolve of a T2 incident denied with the instructive error while t2a listed incidents (wm_ keys); the full browser OAuth flow in Playwright — login → consent screen → approve → code at callback → token exchange → MCP `list_incidents` with the access token; `/ui/settings` MCP section screenshotted. Tests: `test_oauth.py` (core + HTTP layer), `test_mcp.py` (keys, bearer resolution, middleware, tools/authz/T3 gate).

---

## ADR-039 — UI doctrine: mobile-first, Tailwind-only, WCAG 2.1 AA — enforced by an axe-core gate
**Status:** Accepted · *Resolves watch#46 (spec-gap). Hardens ADR-011's working surface with three standing rules and a gate that enforces two of them.*
*(Palette rules superseded by ADR-072's tokens; the utilities-on-elements rule stands.)*

**Context.** The `/ui/` surface grew feature-by-feature: Tailwind was adopted mid-stream (one hand-written `ops-*` CSS block survived in the environments renderer), the design was never verified at phone widths, and the dark-on-dark secondary text (`text-slate-500/600` on slate-900/950, ≈4.0:1) sat below the WCAG AA 4.5:1 floor across ~90 usages. Dave's directive (2026-07-11): flip to a **mobile-first philosophy** (phenomenal phone experience first, desktop adds), meet **minimum accessibility standards**, and gate it — locally and in the staging pipeline — "using Google Lighthouse or a similar tool."

**Decision.**
1. **The gate is axe-core inside the tiered e2e suite** (`e2e/a11y.spec.ts`, `@axe-core/playwright`) — "or similar" resolved deliberately: Lighthouse's accessibility category *is* axe-core, and running the engine directly in the existing Playwright suite means authenticated pages, a fixed page list (a broken page can't silently drop out), and **both gate placements for free** — the suite already runs locally (`make e2e`, pre-commit) and as the pipeline's staging Smoke stage (#30 tiering; the spec is untagged → runs everywhere; `make a11y` greps `@a11y` for the standalone run).
2. **The standard: WCAG 2.1 A + AA, zero violations,** scanned at BOTH a mobile viewport (390×844 — the primary experience) and desktop (1280×800), across every `/ui/` page, the landing page, and one detail page per record type. DRF's stock login template is excluded (not ours).
3. **The gate also enforces the mobile-first floor: no page may scroll horizontally at any supported viewport.** Mobile-first here means: base styles are the phone design, `md:` adds for desktop (`max-md:` overrides are prohibited — audit found zero, and the floor keeps it that way); wide content scrolls inside an `overflow-x-auto` container, never the page.
4. **Tailwind-only styling** (standing rule, now doctrine): utility classes on elements; the `[x-cloak]` rule in base.html is the single sanctioned raw-CSS exception. The last violation — the environments `ops-*` block — moved into `_json_node.html` as conditional utilities (the template knows each value's shape at render time, so the contextual CSS selectors became `{% if %}` branches).
5. **Contrast floors, not a palette change:** the dark visual language stays; `text-slate-500/600` body-size text became `text-slate-400` (≥ ~6:1 on slate-900/950) everywhere, inline links in prose carry `underline` (axe `link-in-text-block`), every `<select>`/bare `<textarea>` gained an accessible name, and long unbreakable tokens in copy-paste `<pre>` blocks wrap (`break-all`).
6. **Sonar hotspot review stays a local hard gate** (the quality gate's `new_security_hotspots_reviewed` condition, enforced by pre-commit `make sonar-scan`); pipeline-side Sonar remains deferred while SonarQube lives only in the local Watchtower (ADR-016 planes).

**Consequences.**
- *Gain:* accessibility and mobile usability are now regressions a commit cannot land with, in the same suite that already gates staging deploys; the doctrine is enforced rather than aspirational; the ops renderer follows the same styling system as everything else.
- *Cost / caveat:* axe checks computed styles, so the gate needs a browser + running app (e2e-tier, not unit-tier); zero-violations is strict — a new page must be born accessible; `break-all` in curl blocks trades typographic niceness for no-overflow (copy buttons are unaffected); this slice is the mobile *foundation* (verified usable at 390px) — the deeper mobile UX redesign (card layouts for dense tables, thumb-reach actions) is follow-up work, not claimed here.
- *Guardrail:* new pages get added to `a11y.spec.ts`'s fixed PAGES list in the same change; secondary text never drops below `slate-400` on slate-900/950; no `<style>` blocks in templates; no `max-md:`; wide tables wrap in `overflow-x-auto`.

**As built.** `e2e/a11y.spec.ts` (axe WCAG 2.1 A/AA + horizontal-overflow floor, mobile+desktop, fixed page list + per-type detail pages), `@axe-core/playwright` dep, `make a11y`. Template fixes: ~90 `text-slate-500/600` → `text-slate-400`, placeholders bumped, 12 `<select>`s + the RCA `<textarea>` labeled, inline links underlined, incidents table in an `overflow-x-auto` wrapper, RCA-create form grid children `min-w-0`, note/export action row wraps, settings `<pre>` blocks `break-all`, ntfy topic links `min-w-0`; `environments.html` `<style>` block deleted with `_json_node.html` rewritten as conditional Tailwind utilities (badges now `bg-{emerald,amber,rose}-500/15 text-*-300`). **Two latent bugs found by the gate's own plumbing:** the smoke/a11y login wait `toHaveURL(/\/ui\/incidents\/?$/)` also matched the login page's `?next=` query — a later navigation could cancel the in-flight login POST (fixed with path-anchored waits in smoke + a11y specs); and multi-line `{# #}` Django comments render as literal text (single-line only). Verified: zero axe violations and zero overflow on all pages both viewports; mobile screenshots reviewed. Tests: `test_env_ui.py` assertions updated to the Tailwind badge classes.

---

## ADR-040 — Tier handoff briefs: the assistant writes the incoming responder's first read
**Status:** Accepted · *Resolves watch#48 (spec-gap). Extends the ADR-036 assistant layer to the escalation handoff; realizes the manual's "confidence scaffold" at the moment a human inherits an incident.*
*(Historical as-built names here predate ADR-069/072.)*

**Context.** Design the detail page from the human need at each tier (Dave, 2026-07-12): a responder who has just been escalated-to opens the incident asking three questions — *what has happened, why am I engaged, what do you need from me?* The timeline answered the first only if read bottom-up and in full; nothing answered the other two. Meanwhile every escalation already flows through ONE function (`services.escalate`, ADR-001/010 — manual API/UI and the auto-escalation commit Lambda alike), and `post_ai_event` (ADR-021) already lands AI findings on the timeline.

**Decision.**
1. **The brief is a timeline event, newest-first.** On every real tier entry via escalation, a handoff brief is posted through `post_ai_event` (`actor=system:handoff`, `data.kind=handoff` + provider provenance). The detail page flips to **reverse-chronological display** (RCA assembly stays chronological — display-only reversal), so the brief is literally the first thing the incoming responder reads, rendered as an emphasized card ("Handoff brief — T3 engaged"). One mental model: the timeline is the incident story; the brief is its latest chapter — annotatable and RCA-visible like any event.
2. **Three fixed sections, tier-framed:** WHAT HAS HAPPENED / WHY {tier} IS ENGAGED (SLA-clock auto vs deliberate, by whom, stated reason) / WHAT {tier} SHOULD DO NOW — the manual's tier roles (NOC / diagnostic technician / shop foreman) framing the ask. `handoff_ai.TIER_ROLES` is the single place those definitions live in code.
3. **Provider seam `handoff_ai` (ADR-034/036 pattern):** `stub | bedrock | conduct` behind `HANDOFF_AI_PROVIDER`, one watch-owned prompt, reusing the existing draft clients. Free-text output — no JSON contract to hold; provenance names the provider/model on the event. **The stub is a real deterministic brief assembled from incident data** (escalation facts, triage classification, age, event count), so the feature is useful with zero model calls.
4. **Generated post-commit, soft-fail always.** `transaction.on_commit` inside `escalate()` behind the `handoff_brief` flag (ADR-003): a model call can never delay, block, or roll back an escalation; any failure logs and the timeline simply lacks a brief. Pages (ADR-013) go out regardless.
5. **T1's brief stays the triage event.** Creation-time framing is already covered by the ADR-036/037 classification post; escalation briefs cover T2/T3 where the handoff pain lives. Revisit if T1 intake needs richer framing.
6. **Cloud note:** the auto-escalation commit Lambda needs `bedrock:InvokeModel` for cloud model briefs (platform follow-up); until then cloud auto-escalations soft-fail to no brief unless the stub provider is configured — the stub needs nothing.

**Consequences.**
- *Gain:* the escalation moment becomes a handoff instead of a context dump — each tier's human gets what/why/now in their own role's terms; provenance + in-stream placement keep it auditable and RCA-visible; zero new models or tables.
- *Cost / caveat:* newest-first display inverts long-held reading order (the RCA export remains chronological); brief quality tracks the history quality (`rca_markdown` is the source); a Lambda-side model call adds seconds to auto-escalation commits when enabled in cloud.
- *Guardrail:* the assistant still never mutates state — a brief is commentary, not a transition; soft-fail is contractual; both flag branches and both actor phrasings (clock vs human) tested; ≥90% coverage + green Sonar + the a11y gate covering the new card.

**As built.** `incidents/handoff_ai.py` (TIER_ROLES + SYSTEM_PROMPT + deterministic stub + bedrock/conduct dispatch), `services.escalate` on_commit hook + `_post_handoff_brief` (actor resolution, triage/age context, `rca_markdown` history), `HANDOFF_AI_PROVIDER` setting, `handoff_brief` flag (on in `local/flags`), newest-first `_detail_ctx` + the emphasized card in `_body.html`. Tests: `test_handoff.py` (stub sections, clock-vs-human phrasing, provider dispatch incl. prompt content, flag branches, soft-fail leaves the escalation intact, detail renders the brief above older events). Ships on the `mobile-ux-phase2` branch with the responder-first detail work (watch#47).

---

## ADR-041 — The escalating human's stated reason: optional, captured, and read first
**Status:** Accepted · *Resolves watch#49. Completes ADR-040 (the brief now has a human's WHY to quote) and closes a latent gap: the UI captured no reason at all.*
*(Historical as-built names here predate ADR-069/072.)*

**Context.** ADR-040's handoff brief answers "why is this tier engaged" — but for a *deliberate* escalation, only the escalating human knows the real answer. The operations manual names three legitimate escalation triggers (exhausted capabilities, exhausted resources, the SLA clock); a human escalating is implicitly attesting to one. Dave's framing (2026-07-12): *"psychologically there's something helpful about not quite forcing the human to say why — but I want to know they exhausted their resources and are escalating for this reason."* Meanwhile the UI's escalate button posted with a bare browser `confirm()` and **captured no reason** (transitions recorded the default "escalated"); the commit Lambda already read `event["reason"]`, but `send_outcome` never sent it — the reason was dropped between the API and the engine on the cloud path.

**Decision.**
1. **Ask, never force.** Escalate opens a small sheet — which IS the confirm — with a **rows=3 textarea, explicitly optional** ("Telling T2 why is *optional*, and it's the first thing they'll read"). An empty reason escalates exactly as before. Signal, not a toll gate.
2. **The prompt names the standard.** The sheet's copy states the escalation contract ("you escalate when you've exhausted your tier's capabilities or resources — or the SLA clock says so"), so the ask teaches the model of escalation the manual defines, at the moment of the decision.
3. **The reason flows everywhere the actor does.** `send_outcome(…, reason=…)` now ships it in the SendTaskSuccess output (the commit Lambda already consumed it — this hop was the only break), and every caller passes it: the /ui/ act view, the DRF API, and the MCP tools. Local mode passes it straight to `services.escalate`. It lands in the `Transition.reason` audit record and is quoted verbatim in the next tier's handoff brief (ADR-040).
4. **Resolve keeps the plain confirm** for now; a resolve-reason ("what fixed it") is a natural follow-up, deliberately out of this slice.

**Consequences.**
- *Gain:* the audit trail and the handoff brief both gain the one thing no model can infer — the human's judgment about what they tried and what's needed. Escalations become accountable without being gated. The cloud reason-drop bug is fixed as a side effect.
- *Cost / caveat:* an optional field will sometimes be empty (by design — the brief then says only that the escalation was deliberate); the sheet replaces the native confirm, so escalate now costs one extra tap (worth it: the old confirm added friction and captured nothing).
- *Guardrail:* optional stays optional (tested: an all-whitespace reason still escalates); the reason is plain text carried as data, never interpolated into engine logic; every path (UI, API, MCP, cloud) passes it or the tests fail.

**As built.** `escalation.send_outcome(reason=…)` + all three callers, `ui_views.act` reading `request.POST["reason"]`, the escalate sheet in `_body.html` (class-driven visibility, `aria-label`ed textarea), `_actions.html` escalate now opens the sheet instead of `hx-confirm`-posting. Tests in `test_handoff.py`: reason → transition → quoted in the brief; empty reason still escalates; `send_outcome` ships `reason` on the cloud path.

**Two bugs the browser found (and one is significant).**
1. **Alpine never initialized htmx-swapped content.** Alpine's MutationObserver does not pick up htmx swaps, so after the *first* swap of `#incident-body`, EVERY Alpine widget inside it was inert — the new FAB and sheet, and (pre-existing since ADR-021) the annotate toggles and the note form's disabled-state binding. Fixed at the seam in `base.html`: `hx-on::after-swap="… Alpine.initTree(event.detail.target)"` (hx-on evaluates via `new Function` — CSP `unsafe-eval`, no inline-script exemption needed). This bug was invisible until a swapped partial contained something that had to *hide* itself.
2. **`x-show`/`x-cloak` are not swap-safe; `@click.outside` is not visibility-safe.** The FAB/sheet now render **closed by default in the server HTML** with Alpine object-syntax class bindings toggling them (`:class="{ 'invisible …': !open }"`), so the closed state never depends on Alpine having booted. `@click.outside` was removed (Alpine skips it only for `display:none` elements, so with visibility-based hiding it fired on the FAB button itself and instantly re-closed the menu); the backdrop handles click-away.

**Provider note.** Local dev now runs triage + handoff briefs through **Conduct** (`TRIAGE_AI_PROVIDER=conduct`, `HANDOFF_AI_PROVIDER=conduct` — they had both silently defaulted to `stub`, which is why no Conduct job records existed). Verified: a `tier_2` job, `gemma4:e4b`, `complete` in Conduct's DB, matching the brief's timeline event to the second. Model output is passed through `_plain()` (models emit markdown despite the prompt; the timeline renders plain text). **Cost: the escalate request now waits ~2.3s for the model** — the escalation itself is already committed (post-commit hook), so only the re-render waits. Async brief generation is filed as a follow-up.

---

## ADR-042 — Get the brief off the hot path; ask what fixed it
**Status:** Accepted · *Resolves watch#49 and watch#50. Refines ADR-040 (handoff briefs) and ADR-041 (escalation reason); realizes the ADR-025 queue seam for a third job kind.*
*(Amended by ADR-072: the pending card polls `/ui/cases/<id>/handoff/`.)*

**Context.** ADR-040/041 shipped with two loose ends the live verification made obvious. **(a)** The brief is written in a `transaction.on_commit` hook, so the escalation is durable before the model is called — but the *request* still waits for it: ~2.3s with Conduct/`gemma4:e4b`, and Bedrock will be worse. The escalating human sits on a spinner for work that isn't theirs. **(b)** ADR-041 asks the escalating human *why*, and then the terminal transition — the one event that says whether any of it worked — records the string `"resolved"`. The RCA assembly, which is the whole reason the timeline is annotated, gets nothing from the moment the incident actually ended.

**Decision.**
1. **Reserve the card in the request; write it off the request.** `escalate()`'s post-commit hook now creates the AI event **immediately** with `data.status="pending"` and an empty body, then hands the writing to the ADR-025 queue as a third job kind (`handoff`). `services.write_handoff_brief(event_id)` is the one implementation both the inline and the queued path call — the same "one services implementation" discipline as ADR-010. The pending card is a **feature, not a placeholder**: the incoming responder is told a brief is coming, rather than watching a timeline silently grow an entry seconds later.
2. **`queue.is_async()` decides who writes it.** The `local` provider is a *no-op*, so enqueueing under it would strand a pending card forever — worse than a slow response. When no worker exists, the brief is written inline exactly as before (`make dev`'s default loop is unchanged); when one does, the request returns instantly. New **`thread` provider** (a daemon thread, explicitly **not durable**) lets local dev exercise the real enqueue → placeholder → poll UX without SQS; cloud uses `sqs` and the existing `run_sqs_worker` picks up the new kind for free.
3. **Three card states, and the failure is visible.** `pending` renders a pulsing "Writing the brief for T2…" that polls a new body partial (`/ui/incidents/<id>/body/`) every 2s; the swapped-in body has no poller, which is how the polling stops. `failed` says so plainly. A failure also marks the card and **re-raises**, so the SQS message redrives — but never into the escalation, which committed long before (ADR-040's soft-fail contract is intact). Redelivery is idempotent: a card that already holds a brief is left untouched.
4. **Resolve asks what fixed it** — the complement to ADR-041's escalation reason, same sheet pattern (optional, the sheet *is* the confirm, replacing the browser `confirm()` dialog), landing on the terminal Transition's `reason`.
5. **The RCA assembly now prints the human's words.** `_rca_line` was dropping `reason` for exactly the two transitions that now carry it (escalate/resolve rendered a generated summary instead). Default filler reasons (`"resolved"`, `"escalated"`, `"acknowledged"`) stay suppressed; anything a human actually typed is quoted on the row.

**Consequences.**
- *Gain:* escalation returns immediately at any model latency — the responder's time is no longer spent on the model's. The T2/T3 human still gets the brief first, now with an honest "it's coming" instead of a silent gap.
- *Gain:* the incident's two most RCA-relevant sentences — *why we escalated* and *what fixed it* — are captured from the people who know them, at the moment they know them, and flow into `rca_markdown` (and therefore into the AI-drafted RCA, ADR-033).
- *Cost:* a polling GET every 2s while a brief is in flight (seconds, not minutes); a third job kind on the queue; the `thread` provider is a local-dev convenience that must never be set in cloud (a crash loses the job — which is the entire argument for `sqs`).
- *Guardrail:* `is_async()` keeps the no-op provider from stranding a card; idempotent write; failure is visible rather than silent; both queue branches and all three card states unit-tested; ≥90% coverage + green Sonar.

**As built.** `queue.py` (`handoff` kind, `is_async()`, `thread` provider), `services.write_handoff_brief` + `_handoff_ctx` + the reserve-then-enqueue hook, `ui_views.incident_body` (+ `ui:incident_body`), the resolve sheet + pending/failed card states in `_body.html`, `_rca_line` quoting human reasons, `QUEUE_PROVIDER=thread` in local `.env`. **Verified live** at 390px: escalate → instant pending card → the brief swapped in by the poll, written by Conduct in a background thread and quoting the escalating human verbatim; resolve sheet → "Pinned the vendor SDK back to 4.2.1…" on the terminal transition and in the RCA export; polling stops on landing.

---

## ADR-043 — The environments screen is a status page, not a JSON viewer
**Status:** Accepted · *Refines ADR-028 (schema-less ops status) on the render side only. The ingest contract and the store are unchanged.*

**Context.** ADR-028 was right to keep the posted status payload **verbatim** and refuse to reason about its shape — the store must not break when the tooling changes. But the screen inherited that refusal: it rendered the newest payload as a generic key/value tree and stopped there. No verdict, no ordering, no staleness, and the *history it was already storing* — snapshots and digests both — was written and never shown. Dave's own tool (`hermit-watch-gen`, in daily use) is the counterexample: worst-first subsystem rows with real numbers, a digest as prose, staleness called out, and Older/Newer through 100 snapshots. The gap between them was entirely UI.

**Decision.** Keep the schema-less **store**; drop the schema-less **screen**.
1. **`incidents/envview.summarize()`** turns a payload into a view model at *render* time, where guessing wrong costs a dull row rather than a corrupted record. It reads the **service shape** (`{worst_state, triage, type, services:[{state, message}]}` — what the hermit agent posts) and, for anything else, **derives a row per top-level object**. A dull row beats a blank screen; the raw payload stays behind a `<details>` disclosure, so nothing that ADR-028 accepted is ever lost.
2. **Worst-first ordering** on the hermit weather ladder (storm › squall › unsettled › calm › serene), with the synonyms real tooling posts folded in (`degraded`, `critical`, `green`…). This is the whole value of the list: the worst thing is where the eye already is.
3. **Staleness outranks the payload.** No update in an hour ⇒ verdict `unknown` and grey dots, with a banner saying so. A dead reporter rendering as healthy green is the one lie a status page must never tell. *Corollary discovered in the browser:* a snapshot you deliberately **paged back to** is history, not staleness — greying it out would misrepresent what the tooling actually said at the time. `summarize(historical=True)` distinguishes them.
4. **The declared verdict wins over the rollup.** "Calm despite one degraded canary" is a judgment a sender is entitled to make; we roll up worst-of only when they didn't say.
5. **Both histories page independently** (`?s=`/`?d=`, clamped, links not buttons — paging is navigation: it survives a reload and a snapshot URL is a thing you paste to someone). Plus a *Special only* digest filter, and Copy-for-Slack retained.
6. **`manage.py seed_env_ops`** (+ `make seed-env-dev`) seeds ~24h of hermit-shaped snapshots that degrade and recover, so the screen can be *seen* — a demo where everything is green teaches the eye nothing.

**Consequences.**
- *Gain:* the screen answers the questions it's for — is anything wrong, which thing, how bad, since when, and what did the tooling say an hour ago — instead of showing a nested blob and leaving all five to the reader.
- *Gain:* no ingest change. Existing senders keep working (they get derived rows); a sender that adopts the service shape gets the good rendering for free.
- *Cost:* the screen now knows *something* about shape. Contained to one pure module with both branches unit-tested, and the raw payload is always one click away when the heuristic reads the payload wrong.
- *Guardrail:* mobile-first (rows stack under the name at phone width rather than wrapping into a ragged column), Tailwind-only, WCAG 2.1 AA via the axe gate; ≥90% coverage + green Sonar.

**As built.** `incidents/envview.py`, `ui_views.env_dashboard` (+ `_history_index`/`_pager`), `templates/incidents/environments.html` + `_env_pager.html`, `management/commands/seed_env_ops.py`, `make seed-env-dev`. **Verified live** at 390px: the recovered-now view (SERENE, four green rows, 1 of 12) and the storm in the history (STORM, MANUAL badge, "looking at the past", payments red at 50.7% success and sorted to the top).

---

## ADR-044 — Replace bootstrap-admin with a fenced provisioner role, and publish the policy
**Status:** Accepted · *Supersedes the "admin for now" stance in ADR-020 and the `gha-apply` AdministratorAccess TODO. Realizes the "Not yet done → scope down the apply path" item in platform `docs/architecture/accounts.md`.*

**Context.** Everything in this project is deployable except the thing that makes it deployable *by someone else*. `watch-bootstrap` — an unrotated admin credential — provisions the estate, deploys to it, and verifies it; `gha-apply` holds `AdministratorAccess` with the comment "the OIDC trust is the real boundary"; `member-access` defaults to `AdministratorAccess`. Any organisation adopting this repo must hand its security team a policy describing what the deployment actually needs, and today the honest answer is "administrator, trust us." That sentence is the single largest thing standing between this codebase and a real engagement — bigger than any feature, because no feature gets deployed without it. Dave (2026-07-13): *"they're gonna have to give to their security team a policy that has specifics of what is needed to run this project."*

**Decision.** Publish the permissions as a **reviewable artifact**, and make the code prove it.
1. **Three identities, not one.** `watch-provisioner` (OpenTofu's identity: create/destroy the estate), `watch-ci-plan` (read-only, already existed), `watch-ro` (humans verifying). The admin credential is needed for exactly **one** step — minting the provisioner — and then never again.
2. **The policy documents ARE the deliverable.** Five plain IAM JSON files in `platform/policies/`, placeholdered (`${project}`/`${region}`/`${account_id}`) so no account id sits in a public repo and one set of documents serves every adopter; `make policies` renders them concrete. A reviewer reads IAM JSON, not Terraform. Terraform merely applies them.
3. **The IAM grant is fenced by a permissions boundary — this is the crux.** The provisioner must create ~25 roles, so it needs `iam:CreateRole` + `iam:AttachRolePolicy`, which **unfenced is a two-call path to administrator**. So: `iam:CreateRole` is conditioned on `iam:PermissionsBoundary` = `watch-boundary`, the boundary **denies all IAM writes** to every role it caps, and the provisioner is explicitly denied any power over the boundary, its own policies, or its own role. It also cannot mint an IAM user, an access key, or a login profile — no long-lived credential can come out of this. Every one of the estate's 25 roles carries the boundary (plumbed through the Terragrunt root, so ~20 stack files stayed untouched).
4. **CI apply holds no powers at all.** `gha-apply`'s entire policy becomes `sts:AssumeRole` on the provisioner (in the hub and in each member); the root config learns to assume a role **in-account** (`WATCH_ASSUME_IN_ACCOUNT=1`), which it previously only did across accounts. Whatever CI can do is now, by construction, exactly what the security team read.
5. **The fence is gated, not merely intended.** `make policy-check` (pre-commit + PR) fails if a document is invalid or oversized, if any `Allow *:*` appears outside the boundary's deliberate ceiling statement, if `iam:CreateRole` loses its boundary condition, or if **any** `aws_iam_role` in the repo stops carrying the boundary. A fence that can rot silently is not a fence.
6. **Proven by use, not by reading.** A full `make live` → `make live-verify` → `make teardown` as the provisioner **with no admin credential in the environment**, once per topology. Teardown is the part that matters: a missing `Delete*` does not surface until you try to leave. Re-proving this is now item 6 of the **major-release checklist**, so the published policy cannot drift from what an adopter signed off on without the release failing.
7. **Honesty about what could not be scoped.** `docs/SECURITY.md` carries an explicit section listing every place we left `Resource: "*"` and why (EC2 create actions have no pre-existing ARN and several of the resources cannot carry tags; ECS/Lambda/SFN/CodeBuild resource-level support is uneven), plus the compensating controls (region conditions, and explicit denies on `RunInstances`, peering, VPN, snapshot-sharing, and key/secret replication — the escape and exfiltration verbs). A reviewer looks for this section first; its absence is what makes a policy look like marketing.

**Consequences.**
- *Gain:* the project becomes adoptable. An adopter hands their security team five JSON files and a document that says what each is for, what it cannot do, and how it was proven — instead of asking for administrator.
- *Gain:* the blast radius of a compromised CI is now bounded by a document, not by a trust policy alone. `gha-apply` cannot create an IAM user, cannot escalate, cannot leave the region, cannot touch the org.
- *Cost:* a real bootstrap step (one admin apply) that we must document rather than hand-wave; and any new AWS service a future stack uses now needs its actions added to a policy **and** re-proved live — which is friction by design, since that friction is the thing an adopter is buying.
- *Cost / caveat:* the boundary means a compromised **provisioner** could still do damage inside these accounts (it is, after all, the thing that builds them). The controls that bound it are: it cannot create durable credentials, cannot escape the region, cannot touch the organisation or billing, cannot delete the audit trail, and cannot weaken its own fence — so an attacker holding it has a loud, time-boxed, account-scoped session, not a foothold.
- *Guardrail:* `make policy-check` in pre-commit + CI; routing of the new stacks asserted by the existing Terratest topology matrix; the live rehearsal per topology tracked as platform#55.

**As built.** `platform/policies/{watch-boundary,watch-provisioner-core,watch-provisioner-data,watch-provisioner-delivery,watch-provisioner-iam}.json`, `modules/provisioner-role`, stacks `account/provisioner` + `member-iam/{nonprod,prod}`, `permissions_boundary` on all 25 estate roles, root `WATCH_BOUNDARY` / `WATCH_ASSUME_IN_ACCOUNT` knobs, `gha-apply` reduced to assume-only, `scripts/policy-check.sh` + `scripts/render-policies.sh` (`make policy-check` / `make policies`), `docs/SECURITY.md` (the handout), major-release checklist item 6.

## ADR-045 — An account-global name has exactly one owner, and the topology decides who
**Status:** Accepted · *Refines ADR-020 (multi-account split) and ADR-044 (the fenced provisioner). Found by the ADR-044 live rehearsal.*

**Context.** The three-topology rehearsal (single-account; two members of a new org; two members of an existing org) was supposed to prove the *policies*. It proved them — zero denials in every topology, the documents transfer unchanged. What it found instead was a **design** mistake, and Dave named it before the code did: *"why would there be an attempt to make two of these GitHub OIDC connections… this is not actually a bug per se but it's revealing a mistake in the design."*

Some AWS names are **account-global**: an IAM OIDC provider (one per URL per account), and — because we deliberately name them per-*project* so that one `WATCH_MEMBER_ROLE_NAME` works everywhere — `watch-provisioner` and `watch-boundary`. Three stacks created a provisioner; two created an OIDC provider. Nobody *owned* either. Ownership was **positional**: it worked only because Terragrunt routing happened to send each creator to a different account. Collapse the topology to one account and the creators land on top of each other (`409 EntityAlreadyExists`) — and, far worse for an adopter, a member account that **already federates GitHub Actions** (which any real org does) would have collided with *their* provider on day one. Self-provisioning an account-global singleton is never correct in an account you do not own.

A second instance of the same confusion: a blank member id meant both *"this stack lives in the current account"* and *"there is no separate member account"*. The root coalesced the first meaning; `prod/deploy` read the raw value and rendered `arn:aws:iam:::root`, which IAM rejects. One rule, re-derived ad hoc in four places, wrong in one.

**Decision.**
1. **Name the two meanings, in one place.** `accounts.hcl` exposes `*_account_id` (*where a stack lives* — always resolves; blank falls back to the current account) and `has_*` (*whether a separate member account exists* — the **only** cross-account signal). Nothing reads `WATCH_*_ACCOUNT_ID` directly any more.
2. **Every account-global name gets an explicit owner stack, and consumers take an ARN.** `modules/oidc-provider` owns the GitHub federation entry; `account/oidc-provider` (hub) and `member-oidc/nonprod` (the pipeline's account) are its only owners. `modules/ci-pipeline-trigger` and `modules/github-oidc` now **consume** the ARN and create nothing — the ARN is fully determined by account + URL, so this costs no dependency.
3. **A non-owner creates nothing.** Owner stacks gate on a `create` input driven by the topology (`has_nonprod` / `has_prod`). In single-account, `member-iam/*` and `member-oidc/*` are deliberate no-ops because the hub's stacks already own those names — not second claimants racing for them.
4. **Adopters never lose a fight they didn't enter.** `WATCH_GITHUB_OIDC_EXISTS=1` adopts an account's existing GitHub federation instead of creating one. We do not destroy or contest infrastructure we did not create.
5. **Two federation points, and only two — by design, not by accident.** GitHub federates into the **hub** (the platform repo's `gha-plan`/`gha-apply`) and into the **pipeline's account** (the watch repo's `watch-ci-trigger`, whose entire power is `StartPipelineExecution`). **Prod federates GitHub nowhere**: nothing in GitHub reaches prod directly — the nonprod pipeline does, by assuming `watch-prod-deploy`. Collapsing the second entry into the hub would be *worse*, not tidier: it would hand the **application** repo a trust relationship with the **management** account.

**Consequences.**
- *Gain:* the repo can be applied into an existing org's accounts without colliding with what is already there — the single most likely first-contact failure for an adopter, and one no amount of policy review would have caught.
- *Gain:* the rule is now checkable without AWS. `TestOneOwnerPerAccountGlobalName` renders all three topologies and fails if two stacks would create the same account-global name in one account (and asserts the estate stays *complete*: every account has a provisioner, the pipeline's account has a federation entry, prod has none). `TestOnlyTheOwnerModuleDeclaresTheOIDCProvider` fails if any other module declares one. Both are mutation-tested — reintroducing the bug makes them fail.
- *Cost:* one more stack per federating account, and a `create` flag that reads like ceremony in the two-member topologies where it is always true. That is the price of ownership being explicit instead of positional.
- *Caveat:* state keys are per-path, not per-topology, so **switching an existing estate's topology in place is not supported** — the state of a stack that changes accounts still names the old account's resources. Adopters pick a topology; only our rehearsal switches, and it does so by releasing (never destroying) the stale entries.

**As built.** `platform/accounts.hcl` (`has_*` + resolving `*_account_id`), `modules/oidc-provider`, stacks `account/oidc-provider` + `member-oidc/nonprod`, `create` gates on `modules/provisioner-role` + `member-iam/*`, `modules/{github-oidc,ci-pipeline-trigger}` reduced to consumers, `prod/deploy` trust fixed, `test/topology_test.go` (`TestOneOwnerPerAccountGlobalName`, `TestOnlyTheOwnerModuleDeclaresTheOIDCProvider`). Issues: platform#57, platform#58.

## ADR-046 — Two questions, not one: who changed AWS, and what actually drifted
**Status:** Accepted · *Builds on ADR-044 (the fenced provisioner), which is what makes the first question answerable at all.*

**Context.** We create and destroy this estate almost daily, and the only thing standing between "the repo describes AWS" and "the repo used to describe AWS" is that nobody clicks. Dave (2026-07-14): *"getting a notification if a resource was changed via the console and not via a terragrunt apply… a daily report if any click-ops events had taken place."*

The instinct to build one alarm is wrong, and Dave caught me conflating them mid-build: *"you may be conflating the drift detection with also seeing if the correct role is taking the correct actions. And while these are kinda related, it's two separate questions."* They are:

| | question | answered by | fails how |
|---|---|---|---|
| **Provenance** | *Who* changed AWS, and were they allowed to? | CloudTrail management events | a console click that changes something we don't manage — real, and causes **no drift** |
| **Drift** | Does reality still match state? | `plan -refresh-only` | a stale-branch `tofu apply` by the *correct* role — correct identity, and **still drift** |

Neither implies the other. One signal cannot answer both, and a report that mixes them tells you something changed without telling you whether to care.

**Decision.** Two checks, one nightly report, **zero new AWS resources**.
1. **Provenance — CloudTrail, no trail required.** `lookup-events` reads CloudTrail Event history, which keeps 90 days of management events for free. Since the report is *daily*, not real-time, we need no trail, no SNS, no EventBridge, no log ingestion — **$0**. Every write event in the last 24h, minus the identities allowed to write.
2. **The allowlist is only honest because of ADR-044.** Before the provisioner, humans and robots were the same identity (admin) and no filter could tell them apart. Now: writes by `watch-provisioner` (OpenTofu), `gha-*` (CI), the estate's own runtime roles (`watch-*-exec`, `watch-build`…), and AWS service principals are expected. **Everything else is reported** — an IAM user, root, an SSO role, any console session, and `OrganizationAccountAccessRole`, which gets its own label: *"a terragrunt run that bypassed the provisioner"*, because that is not a stray click, it is us failing to use our own fence.
3. **Drift — `plan -refresh-only`, driven off the state bucket.** Refresh-only compares state to reality and reports nothing else, which is the only thing that survives our operating model: a plain `plan` screams "500 to add" every time the estate is torn down, which here is a normal Tuesday. We iterate the state objects rather than `run --all`, because `run --all` aborts when a torn-down stack's dependency has no outputs — the first version did exactly that and cheerfully reported "clean" while a hand-edited role sat in front of it.
4. **Silence is the feature.** The report is parsed from plan JSON, not grepped from its prose, because OpenTofu says "has changed" whenever a refresh turns `tags = null` into `tags = {}`, or fills in a computed `url`. Those fire nightly, forever, and are not drift. The rule that separates them: *a key absent from state that appears in AWS is an addition (drift); a key present but empty that AWS fills in is computed (ignore).* **A report that is never clean is a report nobody reads**, so noise is a correctness bug, not a cosmetic one.
5. **Delivered as one GitHub issue**, opened/updated when there is something to say and **closed when the estate is clean** — a quiet estate is silent, a noisy one has exactly one place to look.
6. **Complements `make doctor`** (#44), which answers a third question — *is anything costing me money* (billable orphans, ghosts). Not merged into this: money and provenance fail differently and are read by different people at different times.

**Consequences.**
- *Gain:* click-ops becomes visible within a day, in the repo, with the identity attached — for $0 of AWS resources.
- *Gain:* it caught **us** on the first run: `watch-bootstrap` (long-lived admin key) doing `RunTask`, `CreateInvalidation`, `StartPipelineExecution` — our own `make live` helper steps still bypassing the provisioner. The report's first true positive was our own discipline, which is the best possible advertisement for it.
- *Proven, not assumed:* the detector was validated by deliberately click-opsing a live resource (hand-tagging `watch-provisioner` in nonprod). The first implementation **missed it**, silently, in both halves. It now catches it in both, and the tag was reverted. A detector that has never fired is not a detector.
- *Cost:* CloudTrail Event history lags a few minutes and holds 90 days — irrelevant for a daily report, fatal for a real-time one. If we ever want real-time or long-term immutable audit, that needs an actual trail, and that is a different decision.
- *Caveat:* an identity in the allowlist that goes rogue (a compromised `watch-provisioner`) is invisible to the provenance half — bounded, deliberately, by the ADR-044 boundary. The drift half still sees what it did.

**The report's first finding, and what we did about it.** It caught **us**: `watch-bootstrap` — the long-lived admin key — doing `RunTask`, `CreateInvalidation` and `StartPipelineExecution`. `make live` was *applying* through the provisioner and then doing its finishing moves as admin. Two holes, both of which made the safe path the one you had to remember to ask for:

- the raw-CLI lifecycle steps (`scripts/lib/xacct.sh`) defaulted to the **admin** `OrganizationAccountAccessRole`;
- and when there was no separate member account, they assumed **nothing at all** — so in the hub (and in the whole single-account topology) they simply ran as whatever credential you happened to hold.

So the fenced role is now the **default, not an opt-in**, in all three places that decide who we are — the terragrunt root, `xacct.sh`, and `topology-check.sh` — and all three assume it **even in-account**. Admin is now the thing you have to ask for, and there is exactly one step that is supposed to: the bootstrap apply that mints the provisioner, which cannot assume what does not exist yet (`WATCH_ASSUME_IN_ACCOUNT=0`, documented in `docs/SECURITY.md` §5). `test/topology_test.go` asserts every stack in every topology writes as the fenced role, hub included — the hub's exemption is exactly what hid this.

This is the point of a drift report that names identities rather than just resources: the first thing it found was not an intruder, it was our own discipline.

**As built.** `platform/scripts/drift-report.sh` (`make drift`), `scripts/lib/clickops_filter.py`, `scripts/lib/drift_filter.py`, `.github/workflows/drift.yml` (nightly, read-only `gha-plan`, one `drift`-labelled issue), `moved` blocks in `modules/provisioner-role` so the ADR-045 count refactor is not mistaken for drift, and the default-role flip in `terragrunt.hcl` + `scripts/lib/xacct.sh` + `scripts/topology-check.sh`.

## ADR-047 — Some first-run steps are scripts, and that is fine: build the boot image from source
**Status:** Accepted · *Refines ADR-044 (the one admin bootstrap step) and explains the root cause behind platform#60/#61/#62.*

**Context.** The ECS task definitions pull `<repo>:bootstrap` — an image that must exist *before* the services can start, but which the pipeline can only build *after* the estate exists. A real chicken-and-egg, and we papered over it: `create.sh` "self-healed" a missing `:bootstrap` tag by **re-tagging whatever image happened to be newest in ECR**. In a long-lived repo that is a build from days ago, so **a fresh estate came up running stale code** — and on a genuinely empty repo (an adopter's first run) it just failed with *"build+push one first"*. The manual step was always there; it was simply undocumented, and the fallback quietly lied about it.

Nearly every bug in the fresh-estate lifecycle descends from that lie:
- migrations ran with the old image, so the **schema lagged the code** — new Lambdas then failed against it, which tripped the deploy-gate alarm, which blocked the deploy that would have migrated it (platform#62, a genuine deadlock);
- the worker's entrypoint (`manage.py run_sqs_worker`) **did not exist** in the stale image, so it exited 0 forever while ECS reported "steady state" (platform#61/#60).

Dave (2026-07-14): *"there is no shame in having some extra scripts that have to be run outside of the tofu apply for the first time creation for an adopter. That's in the same spirit as us having the bootstrap role that has to be done to create the provisioner role."*

**Decision.** Stop pretending the boot image is part of the resource graph. **`make bootstrap-image`** builds the app image from source and pushes `<repo>:bootstrap` — run once, before the first `make live` in a fresh account.
1. **It is an honest first-run step, like the admin apply that mints the provisioner** (ADR-044 §5). Both are cases where a graph cannot bootstrap itself, and a documented script beats an implicit fallback that only works if the system is already working.
2. **The estate boots on the code you are deploying.** Not "whatever was newest". That deletes the schema/code skew at its root rather than sequencing around it — the Lambda-ordering fix (platform#62) remains correct on its own merits, but it is no longer load-bearing for a fresh estate.
3. **The re-tag fallback survives, demoted and loud.** Standing an estate back up after a teardown may legitimately reuse the existing image; that path now *says* it is doing so and points at `make bootstrap-image` for current code. What it may no longer do is stay silent.
4. **`--platform linux/amd64`, explicitly.** Fargate runs amd64; an arm64 image built on an Apple laptop starts, fails to exec, and is reported by ECS as a stopped task — indistinguishable from a crash loop, and an hour to diagnose.

**Consequences.**
- *Gain:* the fresh-estate path is a straight line — build the image, apply, migrate (current code), seed, deploy. No window in which some components run yesterday's code and others run today's.
- *Gain:* an adopter's first failure is now a sentence telling them what to run, instead of `ERROR: no images to seed :bootstrap`.
- *Cost:* one more manual step in the first-run story, and it needs Docker. Accepted deliberately: the alternative is not "zero steps", it is "one step that happens invisibly and wrongly".
- *Guardrail:* `make live` must complete **in one shot** on a fresh estate. That is the standing acceptance test for this whole lifecycle — Dave: *"Until make live works again in one shot, we keep fixing."*

**As built.** `platform/scripts/bootstrap-image.sh` (`make bootstrap-image`), the demoted+loud re-tag fallback in `scripts/create.sh`, and the first-run step documented in `docs/TOPOLOGIES.md` §1.

## ADR-048 — The deploy gate watches a broken engine, not a missed incident
**Status:** Accepted · *Refines ADR-001 (a failed execution is alarmable) by splitting the one alarm into two signals. Root-caused via platform#64.*

**Context.** ADR-001 made a deliberate choice: a missed escalation — a T3 incident whose SLA elapses with no resolution — ends its Step Functions execution in a `Fail` state (`EscalationExhausted`), which increments `AWS/States ExecutionsFailed`, which raises the `watch-<env>-escalation-failed` alarm. That is the escalation-correctness KPI, and it is correct: a missed incident *should* page on-call.

The mistake was **reusing that same alarm as the CodeDeploy rollback gate.** `ExecutionsFailed` counts *any* failed execution — both the deliberate `EscalationExhausted` (a real business outcome) and a genuine engine break (a Lambda throwing because the image is broken or the code is ahead of the schema — the platform#62/#63 family). So the gate could not tell "someone missed an incident" from "this deploy broke the engine", and treated both as a reason to roll back.

It bit exactly as you'd predict. A single **seeded demo incident**, left unresolved, walked T1→T2→T3 and exhausted ~1h45m after seeding, failing its execution and latching the alarm (an `AWS/States` metric goes *silent* between failures, and a silent metric with `treat_missing_data = notBreaching` still left the alarm stuck in ALARM). Hours later a routine redeploy hit `ALARM_ACTIVE` at DeployStaging and rolled back — a deploy blocked by ordinary, correct incident behavior. In production the same shape is worse: a real T3 incident nobody gets to in time would freeze all deploys.

**Decision.** Two concerns, two alarms.
1. **On-call / KPI** stays `watch-<env>-escalation-failed` on `ExecutionsFailed` (missed escalation *or* engine error). It pages a human. **It no longer gates deploys.**
2. **The deploy gate** is a new alarm, `watch-<env>-escalation-engine-error`, on **`LambdaFunctionsFailed`** — the decision/commit Lambdas actually throwing. That is precisely "this deploy broke the engine"; a deliberate `EscalationExhausted` `Fail` raises *no* Lambda failure, so a missed incident can never roll back a deploy. CodeDeploy's `rollback_alarm_names` (staging and the gated prod promote) point here.
3. **The gate self-resets.** Its alarm is metric-math `FILL(LambdaFunctionsFailed, 0)`, so missing datapoints read as an explicit `0` and it returns to OK once the Lambdas stop failing — instead of latching. Without this, the very deploy that would *fix* a broken Lambda could never install (the deadlock platform#62 first hit; we will not re-introduce it in the gate itself).

**Consequences.**
- *Gain:* legitimate incident outcomes and seeded demo data never block deploys. The one-shot `make live` is robust to un-resolved incidents, and prod deploys are not hostage to on-call response time.
- *Gain:* the gate now fires on the thing it is actually for — a broken engine — and catches the platform#62/#63 failures unchanged (they are Lambda throws).
- *Cost:* `LambdaFunctionsFailed` also counts a Lambda failure that Step Functions *retries and recovers*; a transient blip during a deploy could trip the gate. Accepted: the gate is conservative by design, deploy-window failures are worth a rollback-and-retry, and the deterministic breaks we care about fail every attempt anyway.
- *Unchanged:* ADR-001's semantics. A missed escalation is still a failed execution and still alarms; we only stopped letting that alarm stop deploys.

**As built.** `platform/modules/escalation/statemachine.tf` (both alarms; `engine_error` on `FILL`ed `LambdaFunctionsFailed`), its outputs, and the gate rewire in `watch/us-east-1/pipeline/terragrunt.hcl` + `watch/us-east-1/prod/deploy/terragrunt.hcl`. `scripts/deploy.sh` diagnostics point at the engine-error gate.

---

## ADR-049 — Watch is a peer system: a webhook in, webhooks out, and no named external system
**Status:** Accepted · *Refines ADR-002 (intake), ADR-005 (degradation), ADR-023 (outbound events). Retires the "runs alongside ServiceNow" framing from spec §1.*
*(§1/§3 amended by ADR-057/058/065/073: Watch ships source adapters and the Sumo playbook endpoint; event names are `case.*`.)*

**Context.** v1 framed Watch as running *alongside* ServiceNow, named ServiceNow as the fallback in the status page's degraded banner, and drew intake as "Sumo webhook → …". None of that was architecture — the code never depended on either — but it read like a dependency: an adopter would reasonably conclude Watch needs ServiceNow behind it and Sumo in front of it. It also put a routing decision in the wrong place. Whether an alert goes to Watch, to another ticketing system, or to both is decided where the alert is *configured* — the alerting platform chooses where its outbound webhook points, or orchestrates a fan-out. That is the operator's concern, and Watch can't observe it anyway.

**Decision.**
1. **Watch's boundary is two contracts, nothing else.** *In:* the intake webhook (`source`, `title`, `source_event_id`, `payload`; M2M shared secret per ADR-008; dedupe per ADR-009). *Out:* the HMAC-signed event webhook (ADR-023 — `incident.created`/`escalated`/`resolved`/`triaged`, `check.completed`, `mode.race.*`) and paging (ADR-013). Watch assumes no particular system upstream or downstream.
2. **Routing and fan-out belong to the sender.** Watch doesn't know or care whether the same alert also went elsewhere: no cross-system dedupe, no sync with another ticketing system. Writing back to another system (posting Watch's incident number to the source, mirroring a resolve into a ticket) is an **outbound subscriber**, not code inside Watch.
3. **No per-vendor intake parsers.** A sender maps its native alert onto the intake contract with its own webhook payload template (which every mainstream alerting tool supports). `source` is a free-form provenance label, never a code switch. If a sender ever can't template, the adapter lives outside Watch until an ADR says otherwise.
4. **The docs and UI name no external system as a dependency or a fallback.** The degraded banner says "follow your team's documented fallback". What that fallback is belongs in the operator's runbook, not in Watch.
5. **Named vendors stay only where they are pluggable adapters behind a seam** — trace stores (ADR-026) and telemetry backends (ADR-016), chosen by config — or as a design reference (ADR-031's record model). Neither implies a dependency.

**Consequences.**
- *Gain:* Watch can be adopted anywhere without implying a ServiceNow or Sumo prerequisite. Each direction has exactly one contract, so a new integration is a webhook template or a subscription, not a code change.
- *Cost:* senders do the mapping work (a payload template). Keeping an alert consistent across two systems that both received it is the operator's problem in the alerting layer; Watch won't reconcile them.
- *Caveat:* outbound reliability is what ADR-023/025 give it — at-least-once over SQS with a DLQ, SQS-native retry, idempotent on `event_id`. Paging is currently dark for Lambda-driven (auto-)escalations until the flag-read gap is fixed (watch#57).
- *Guardrail:* a new integration starts as an outbound subscription or a sender-side template; any proposal for vendor-specific code inside Watch needs its own ADR.

---

## ADR-050 — Escalation correctness: a review conversation grades the judgment, timestamps grade the timing
**Status:** Accepted; amended and built 2026-11-28 (see the amendment) · *Resolves watch#52 (spec-gap). Consumes ADR-041/042 (stated reasons), ADR-036 (TriageDecision), ADR-021 (Annotation).*

*(1.0 audit: the PR #60 implementation note here was superseded by the amendment below, which is built.)*

**Context.** The operating model's central measure is escalating *correctly*, not fast and not rarely: a T1 who escalates what they could have fixed burns T2's time; a T1 who sits on what they can't fix burns the customer's. Watch records every escalation, and since ADR-041/042 it records the human's *why I escalated* and *what fixed it* — but grades nothing, so nobody learns. The hard part is that "correct" mixes two different questions. *Was escalating the right call?* is a judgment that needs to read the reasons. *Was it on time?* is a fact the timestamps already know. An auto-escalation (the SLA ran out, nobody acted) has no judgment to grade at all — it is, by definition, a timing failure.

**Decision.**
1. **Two axes, two graders.**
   - **Judgment — AI-graded, human escalations only.** After an incident resolves, a grading job reads each human escalation's stated reason against the resolve reason ("what fixed it"), the tier that fixed it, and the timeline, and grades it `warranted | premature | undetermined` with a one-line justification. *Premature* = the fix was within the escalating tier's role (`handoff_ai.TIER_ROLES`). `undetermined` is a first-class answer when the reasons are empty or the evidence is thin — never a guess.
   - **Timing — measured, never AI.** For every tier exit: `time_in_tier / tier_sla` and whether an ACK happened. An auto-escalation is recorded as **`unattended`** (no grade on judgment); a human escalation that came after >80% of the SLA is **`late`**. Deterministic, from Transition timestamps.
2. **Grades are annotations, never edits.** Each grade is an `EscalationGrade` row (transition, axis, grade, justification, grader `system:grader` + provider provenance, created_at), append-only and RCA-visible like ADR-021 annotations. The `Transition` audit record is never mutated.
3. **The AI triage assistant is graded on the same scale as a T1.** A `TriageDecision` (ADR-036) is gradeable the same way once the incident resolves: an auto-resolve that turned out real, or a `no_action` on a false positive, is a graded miss. The assistant gets no special pass for being software.
4. **Who sees what.** A responder sees their **own** grades (on their settings page and on each incident they escalated). The team sees **per-tier rates only** — warranted/premature/unattended/late by tier and week, and the assistant's rate alongside. No per-person leaderboard. The point is a feedback loop, not a scoreboard.
5. **Off the hot path, provider-seamed.** Grading is a fourth ADR-025 queue job kind (`grade`), enqueued on resolve, idempotent per transition. Provider seam `grade_ai` (`stub | bedrock | conduct`, ADR-034 pattern); the stub grades from structured facts only (fix tier vs. escalating tier) and says `undetermined` otherwise. Behind the `escalation_grading` flag (ADR-003), both branches tested.

**Amended 2026-11-28 (Dave): grading is a conversation, not a pipeline; built.** "It's less software and more some prompts we store, and a Claude session has an interactive session with the human." Watch already assumes an AI assistant is there to collaborate (ADR-068), so judgment grading is done by a person with an assistant over MCP, not by a background grader. This replaces §2's `system:grader` and §5 (the queue job, the `grade_ai` seam and the `escalation_grading` flag). §1's two axes, §3 and §4 stand.
- **The prompt is stored, versioned with the code:** `incidents/prompts/grade_escalations.md`. MCP serves it as the `grade_escalations` prompt. It holds the rubric, how to run the session, and the ground rules.
- **Timing is computed, never stored:** `grading.record(case)` measures each tier exit against that tier's limit in the mode it ran in: `on_time`, `late` (a person after 80%) or `unattended` (the clock or unanswered nudges).
- **Judgment is recorded by the person:** `record_escalation_grade`, `POST /api/cases/<n>/escalation-grades/` or `wt grade`.
  - It writes an append-only `EscalationGrade` row (case, a person's escalation or a triage decision, grade, justification, graded_by, assisted_by), plus a history entry.
  - T2 or T3, once the incident is resolved. A later grade of the same subject supersedes in reports.
- **Who sees what (§4):** the reports page shows per-tier timing and judgment rates, and triage's grades alongside. The settings page shows you your own escalations' grades. There's no per-person view.
- **The record:** `get_escalation_record` / `GET /api/cases/<n>/escalation-record/` / `wt grade <case>` gives the conversation everything. The ADR-068 contract covers both new endpoints.

**Consequences.**
- *Gain:* the reasons ADR-041/042 capture now pay off as learning; the KPI becomes measurable per tier and for the assistant on the same terms.
- *Gain:* keeping timing deterministic means the most contestable number (was it late?) is never an AI opinion.
- *Cost:* AI judgment on free text is noisy; mitigated by `undetermined`, the one-line justification, and visibility to the person graded so a bad grade can be challenged with an annotation.
- *Guardrail:* grades never feed authz, paging, or routing automatically; any future "learn the routing" use of grades needs its own ADR.

---

## ADR-051 — Per-tier assistant cadence, and the drafted update email with a countdown
**Status:** Accepted; built 2026-11-28 (as built at the end) · *Resolves watch#53 (spec-gap). Builds on ADR-040 (handoff brief), ADR-025/042 (queue), ADR-013 (paging seam), ADR-035/053 (mode). Adds an email seam.*

*(1.0 audit: the PR #60 implementation note was superseded by the as-built section below: the cadences, the `update_email_autosend` flag and `case.update_sent` are built; `WATCH_AUTO_SEND_ENABLED` is gone.)*

The prototype uses a separate `operations_tick` command, per-communication automatic-send approval and an additional setting `WATCH_AUTO_SEND_ENABLED` that defaults on for local outbox delivery. It does not implement this ADR's `update_email_autosend` default-off flag or put the new behavior behind ADR-003 flags. These are deviations to decide, not replacements of ADR-003/051. Before external delivery, converge on the existing queue/cadence runtime, default-off flags and the approved provider/recipient contract. No cloud runtime or email transport is supplied by PR #60.

**Context.** ADR-040 serves each tier at the moment it's engaged. After that, each tier fails differently: **T1 drifts** (sits on an incident without progress), **T2 fragments** (several incidents, none owned end to end), **T3 gets interrupted** (pulled in without context — already served by the brief). Separately, a large share of an incident's busywork is the **status update**: someone has to tell stakeholders what's happening, on a rhythm, and it's the first thing dropped under pressure. Discussion (2026-11-12) extended the nudge idea: the assistant should *draft* that update and give T1 a short window to edit, send or cancel it — and some updates should go out on their own if nobody acts.

**Decision.**
1. **One cadence scheduler, per-tier behavior.** A `cadence_tick` job wakes every minute (*amended 2026-11-29, ADR-074:* it runs inside `operations_tick --loop`, locally and as the cloud `operations` service; the EventBridge Scheduler → SQS plan was never built) and finds incidents with a nudge or digest due. Each cadence is its own flag: `cadence_t1_nudge`, `cadence_t2_digest`, `update_email_drafts`. T3 gets nothing recurring — the brief is T3's surface.
2. **T1 progress nudge (~5 min).** Posts an AI timeline event: what has changed since the last nudge, and the next runbook step. **Unanswered nudges escalate:** after **N consecutive nudges with no T1 activity** (default N=2, i.e. ~10 min) the incident escalates with actor `system:nudge`. Activity = an ACK, a note, an edit/send/cancel of an update draft, or any action. The escalation goes through the **same** path as a human's (`services` → `SendTaskSuccess(outcome=ESCALATE)`, commit Lambda as sole writer, ADR-001/007/010) — a second *reason* to escalate, not a second engine.
3. **Drafted update email with a countdown.** On its own cadence, the assistant drafts a stakeholder update (what happened, current status, next update time) and posts it as a timeline card with a **countdown** (default **5 min**, **2 min in race mode**, configured per tier and mode alongside the SLAs). T1 can **edit**, **send now**, or **cancel**. When the countdown expires untouched:
   - if the recipient list is marked `auto_send`, the draft is sent as-is, labeled in the timeline as auto-sent;
   - otherwise the draft lapses **and counts as an unanswered nudge** (feeding §2's escalation).
4. **Recipient lists are per incident, and any list may auto-send.** An incident carries recipient lists (seeded from defaults by source/subject area — ADR-052); each list has an `auto_send` toggle, **default off**. Dave's call (2026-11-12): internal and external lists alike may be set to auto-send — the operator decides per list, Watch doesn't impose a split. Guardrails because that includes customer-facing mail: the toggle is explicit per list (never inherited silently), every auto-sent message is labeled as AI-drafted/auto-sent in the timeline and the email footer, and a single `update_email_autosend` kill-switch flag disables all auto-send at once.
5. **Email is a provider seam.** `notify_email.send(...)` beside the ntfy `notify()` seam (ADR-013): Django's console backend locally (drafts and sends visible in the server log, no real mail), **Amazon SES** in the cloud (needs a verified domain/sender in the account — a platform follow-up). Every send is an audit row (recipients, subject, body hash, who/what sent it, status), and emits an outbound event (`incident.update_sent`, ADR-023/049) so other systems can see the update without Watch knowing about them.
6. **T2 hourly digest.** One digest per hour to the current T2 on-call (ADR-012): open T2 incidents, what moved, what stalled. Delivered through the email seam and shown on the incident list. **Suppressed in race mode** (ADR-053) — nobody reads an hourly digest during an outage.

**Consequences.**
- *Gain:* T1 drift becomes visible and self-correcting; the status update — the first thing dropped under pressure — is drafted for the responder rather than demanded of them.
- *Gain:* nudge escalation reuses the one escalation path, so ADR-001's provable timeline and the sole-writer rule are intact.
- *Cost:* effectively shortens T1's window from the SLA to ~N×nudge interval for an *inactive* T1; intended, and tunable via N.
- *Cost / risk:* auto-sending AI-drafted mail to external recipients means a wrong sentence can reach a customer with no human reading it. Accepted by explicit per-list opt-in; mitigated by labeling, the kill switch, and the audit row. Revisit if a bad auto-send ever happens.
- *Dependency:* the cadence runs on the worker (ECS), not the escalation Lambdas, so it isn't blocked by watch#57; but anything it calls inside `services` that is *also* Lambda-reachable must not rely on flags until #57 lands.

**As built (2026-11-28).**
- **Runtime:** the operations sweep (`make operations` locally) is the cadence runtime. `incidents/assistant.py` holds the three cadences.
- **Flags:** each cadence has its ADR-003 flag, default off: `cadence_t1_nudge`, `update_email_drafts`, `cadence_t2_digest`. They're on in `local/flags`.
- **Timers:** the intervals are catalog timers (ADR-070):
  - `t1_nudge` 5m / 3m in race;
  - `update_cadence` 30m / 15m;
  - `t2_digest` 1h.

  The draft countdown is the existing `review_window` (5m / 2m).
- **§2 nudges:**
  - Case fields `next_nudge_at`, `last_nudge_at` and `unanswered_nudges`.
  - A nudge is answered by any history entry from a person since it was posted.
  - `NUDGE_ESCALATE_AFTER` (2) unanswered nudges escalate through `services.act` as `system:nudge`.
  - The nudge text comes from `NUDGE_AI_PROVIDER` (stub | conduct | bedrock), falling back to the stub so a nudge always posts.
- **§3 drafts:**
  - Drafts are ordinary communications written by `system:t1-assistant`, one waiting for review at a time.
  - An untouched AI draft that isn't authorized to send itself lapses and adds an unanswered nudge.
  - An auto-sent AI draft is labeled in the history and in the email footer.
- **§4 recipients:**
  - The draft goes to the case's automation-policy recipients, and inherits the policy's `auto_send` toggle (per policy, default off).
  - The kill switch is the `update_email_autosend` flag (default off), which replaces the prototype's `WATCH_AUTO_SEND_ENABLED` setting.
  - **Not built:** per-incident recipient lists, each with its own toggle.
- **§5 email seam:**
  - `incidents/notify_email.py`, with `WATCH_DELIVERY_MODE` set to `local` (the outbox only) or `django` (Django's `EMAIL_BACKEND`: console locally, SES later).
  - Every send keeps its `OutboxMessage` receipt, now with a `transport`.
  - Every send emits `case.update_sent` (ADR-069 naming).
- **§6 digest:**
  - A `TierDigest` record, emailed to the T2 on call when they have an address. It's never empty, and there's none in race mode (ADR-053).
  - It's shown on the incident list, at `GET /api/digest/`, by MCP `get_t2_digest` and by `wt digest`.

---

## ADR-052 — The SME layer: subject areas, engaged without touching the tier or the clock
**Status:** Accepted; partly built. Built: `SubjectArea`, Engage specialist (tier and clock untouched), `SmeEngagement` with an acknowledgement deadline, and an in-app page record. Not built: paging through the `notify` seam, `match_hints` suggestions, the `case.sme_engaged` event and the AI-written brief. · *Resolves watch#54 (spec-gap). Orthogonal to ADR-007 (tiers/tokens), ADR-012 (on-call), ADR-008 (authz).*

*(1.0 audit: see the status line for what's built. The PR #60 note was superseded.)*

**Context.** Escalating T2→T3 buys *authority*; it doesn't buy the one engineer who knows the payments SDK integration. Today the only lever in the UI is *escalate*, which is the wrong lever for "I need the person who knows this", and using it for that both distorts the escalation-correctness signal (ADR-050) and spends T3's time.

**Decision.**
1. **`SubjectArea` is its own model, not a Group.** `name` (e.g. Payments, Auth), `description`, `members` (users), and `match_hints` (services/components/keywords used to suggest an area). Groups stay capability/authz (ADR-008); subject areas are *knowledge*. Mixing them in one mechanism is exactly what this ADR separates.
2. **"Engage SME" is an action next to escalate.** It targets a subject area or a named person. It **does not** change tier, **does not** consume the task token, **does not** pause or alter the SLA clock — ADR-007 stays exactly as is; the incident still escalates on time if it should.
3. **Engaging pages and briefs.** It pages the target (ADR-013 seam — per-user topic; area → its members) and posts an **SME brief** on the timeline addressed to them: what has happened, what we need from you specifically, what has been ruled out (the ADR-040 pattern with an SME framing). The engaging human's stated reason (ADR-041 sheet) is the routing input and appears verbatim.
4. **Suggested, not automatic.** The detail page suggests areas from `match_hints` against the incident (source, payload, triage classification). Engagement is always a human action in v1.
5. **Authz.** Any tier member who can act on the incident (ADR-008 tier-or-above) may engage an SME. An engaged SME can comment and annotate; they can ACK/escalate/resolve only if their own tier allows it — engagement grants no authority.
6. **Audit.** An `SmeEngagement` row (incident, target, engaged_by, reason, engaged_at, acknowledged_at) plus a timeline event and an outbound `incident.sme_engaged` event (ADR-023).

**Consequences.**
- *Gain:* escalate now means *authority* and Engage SME means *knowledge*; ADR-050's grading gets a cleaner signal (an escalation that should have been an SME engagement is gradeable as `premature`).
- *Cost:* a second roster to maintain (subject-area membership) next to the tier Groups and the on-call rota.
- *Guardrail:* SME engagement never touches the token, tier, or SLA; any future "engagement pauses the clock" idea needs its own ADR because it would change the engine.

---

## ADR-053 — Race mode becomes visible and consequential; humans switch it, AI only proposes
**Status:** Accepted; built 2026-11-28 (#78, as built below) · *Resolves watch#55 (spec-gap). Realizes the deferred behavior of ADR-035; ties together ADR-036 (triage), ADR-051 (cadence), ADR-050 (grading).*

*(1.0 audit: the PR #60 note was superseded by the as-built section below: the band, suggestions, mode-aware deadlines and the ASL `TimeoutSecondsPath` change are built.)*

**Context.** ADR-035 made highway/race an audited system state and stubbed it to highway, with Django admin as the only toggle. So the mode is a fact the system knows and no human can see or act on — the opposite of the operating model, where race mode is supposed to change how everyone behaves. The real question (watch#55) was **who switches it, on what evidence, and what switches it back**.

**Decision.**
1. **Humans switch it, both ways.** A T2-or-above user opens or closes a race window from the UI, with a required reason (ADR-035's `open_race_window` / `close_race_window` — the model is unchanged). Admin stays as a fallback, not the interface.
2. **AI only proposes.** When a triage decision (ADR-036/037) crosses a severity threshold — e.g. several `REAL` + `INTERNAL` classifications in a short window, configured in the routing matrix — Watch posts a **"Suggest race mode"** prompt to T2+ with the evidence that triggered it. It never flips the mode. The suggestion and its outcome (accepted / dismissed) are recorded, so the proposer is gradeable (ADR-050) like everything else.
3. **Legible: the whole surface changes.** While race mode is on, the `/ui/` chrome changes unmistakably (a persistent top band, not a badge on a card) showing who opened it, when, and why — Tailwind-only, WCAG AA (ADR-039), and not conveyed by color alone. After **N hours** (default 4) the band adds a "still racing?" prompt to the people who can close it; it never closes itself.
4. **Consequential: one mode, many knobs, applied at the next boundary.**
   - **Tier SLAs tighten** (per-mode values next to `TIER_SLA_SECONDS`). Because tier timeouts are static `TimeoutSeconds` in the ASL today, each tier's wait switches to **`TimeoutSecondsPath`** fed by the tier-entry step, which resolves `tier_sla(tier, current_mode())`. A mode change applies at the **next tier entry** — running timers are never rewritten (ADR-007's one-token-per-tier stays simple).
   - **T1 nudge cadence and update-email countdown shorten** (ADR-051: 5 → 2 min).
   - **T2 hourly digest is suppressed** (ADR-051).
   - **Triage false positives require a human confirm** instead of auto-resolving (already the race branch of `dispose()`, ADR-036).
   - Opening/closing emits `mode.race.{opened,closed}` (already built) so other systems can follow.
5. **Out of scope:** a conference bridge / war-room channel. Watch has no such concept yet; opening one on race start can follow as an outbound subscriber (ADR-049) without Watch modeling it.

**Consequences.**
- *Gain:* the mode finally changes behavior, and every behavior hangs off the single `current_mode()` read path (ADR-035).
- *Gain:* human-only switching keeps a false-positive triage from putting the whole team into race mode; the AI's evidence still surfaces fast.
- *Cost:* the `TimeoutSecondsPath` change touches the ASL (watch + the deployed copy in platform, in lockstep) and the tier-entry step.
- *Guardrail:* nothing switches race mode automatically, in either direction; any future auto-close or auto-open needs its own ADR.

**As built (2026-11-28, #78).**
- **Switching:** `modes.switch(user, mode, reason)` needs T2 or T3 and a reason both ways; the all-clear reason is stored on the window. The page lives at `/ui/mode/`, with `/api/mode/`, MCP `switch_mode` and `wt mode race|highway --reason`. This replaces ADR-038's T3-only `open_race_window` / `close_race_window` tools.
- **The band:** it renders at the top of every page's content (`incidents/_mode_band.html`, via a context processor). It reads "⚑ Race mode" with the reason, who and since when; on a phone it compacts to the flag, the words and the switch link. It isn't color alone.
- **"Still racing?":** the prompt is a catalog timer (`still_racing`, 4h, ADR-070). Answering it (`keep_racing` / `wt mode keep`) resets the interval, and race mode never closes itself.
- **Suggestions:** after `RACE_SUGGEST_AFTER` (3) real, internal triage decisions in `RACE_SUGGEST_WINDOW_MINUTES` (30), triage creates a `RaceSuggestion`. There is one open at a time, and only in highway. Starting race mode accepts it; dismissing needs a reason; both are recorded.
- **Consequences in force:** race timer values (ADR-070) and the false-positive human confirm (ADR-036).
- **The T2 digest suppression** was built with the digest (ADR-051, 2026-11-28).
- **Not built:** the suggestion thresholds are settings, not yet routing-matrix entries.

---

## ADR-054 — Assess signals before creating incidents; measure response from promotion
**Status:** Accepted; implemented in the assessment workflow. Refines ADR-009, ADR-021 and ADR-031; preserves ADR-001/007/010's incident engine.
*(Storage superseded by ADR-069 (one `Case`); dedupe is open-cases-only (ADR-009/069 §7); ADR-069 §8 deliberately broke the incident-only contract.)*

**Context.** A reported concern is a request to establish customer impact. Treating every concern as an incident mixes healthy investigations with service failures and makes incident response metrics misleading. A supplier advisory is useful evidence, but does not establish impact for every customer using that supplier. Evidence gathered before an incident must remain available throughout investigation and review.

**Decision.**
1. **Assessment is the entry point.** Customer concerns, monitor signals, supplier notices and operator reports create an Assessment containing the original signal, source, signal/receipt times, customer, service, supplier, owner and delivery identity. Delivery deduplication is source-scoped and applies to open cases (ADR-009/069 §7); a re-delivery after closure opens a new case. New occurrences use new delivery identities.
2. **Three explicit outcomes.** Recorded evidence supports no-issue closure, monitoring/inconclusive, or promotion to an Incident. A determinate conclusion needs evidence and a confidence level. Missing, stale, ambiguous or insufficient data does not establish health. New checks/evidence require reconsideration of the current conclusion. No-issue closure creates no Incident or incident execution.
3. **Customer-scoped diagnosis.** Explicit supplier/service/customer mappings fan an advisory into separate assessments. Saved read-only checks retain the provider, rendered query, observation window, sample coverage, comparator, threshold, baseline where relevant, result and execution outcome. Volume comparisons can allow expected variability. A healthy unrelated operation does not clear a failing customer journey. Operator-recorded results are labeled separately from executed diagnostics; example data is never represented as live evidence.
4. **Explicit automation policy.** The most specific active matching policy chooses diagnostic checks and permitted dispositions. Confirmed degradation may promote automatically; independently established health may close without human intervention. Inconclusive diagnosis remains an assessment. Responder intervention during automated diagnosis leaves disposition for human review. An immediate-incident policy exception requires an audited reason; a model cannot invent authorization.
5. **One promotion and one incident clock.** Promotion locks the Assessment and creates its one-to-one Incident idempotently. Incident time starts at promotion. Signal time, receipt time and assessment history remain distinct, so pre-incident delay is not lost or silently counted as incident response. Incident escalation continues through the existing engine; failed dispatch is visible and retryable, without creating a second Incident. Tier-token retries do not extend an existing assessment-driven deadline.
6. **One append-only source history.** Each signal, diagnostic, conclusion, disposition, intervention, communication action and incident transition appends a source event. Existing lifecycle Transitions remain authoritative and append linked snapshots into the case history. Corrections append rather than overwrite. Application save/update/delete/upsert paths enforce append-only behavior; this is not a database-administrator tamper-proof ledger.
7. **Honest reporting cohorts.** Assessment volume, automatic no-issue closure, human review, inconclusive outcomes and conversion are measured independently of incident performance. Incident MTTA uses the first acknowledgement and MTTR the resolution transition, both relative to promotion. No-issue assessments are excluded. Missing measurements remain missing; sample counts accompany averages. Reports filter by customer, service, supplier, severity and time, and link back to source cases. Communication SLA, origins, bridges, recurrence and verified corrective-action completion are separate measures. Fictional examples are excluded by default.
8. **Compatibility is deliberate.** Existing incident-only integrations and historical records retain their contract until adapters are migrated. New assessment/signal intake is assessment-first. Do not fabricate historical pre-incident evidence or silently reinterpret existing integration IDs. All authenticated users may read; responder decisions and tier actions retain their authorization checks.

**Consequences.**
- Healthy investigations provide useful operational outcomes without improving incident MTTA/MTTR artificially.
- Supplier status is translated into evidenced customer impact, with uncertainty preserved.
- The evidence chain survives promotion and feeds the workspace, RCA and reports without disconnected copies.
- Policies, sample coverage and dependency mappings require maintenance; automatic assessment is only as useful as its configured checks.
- This implementation does not connect customer mailboxes or supplier accounts. Collectors must adapt approved sources to the intake contract. Real provider credentials and business SLIs are deployment configuration, not demonstration fixtures.

---

## ADR-055 — Reviewable communication and a shared workspace from investigation to RCA
**Status:** Accepted; implemented with local delivery. Refines ADR-011/021/031/051/052 and builds on ADR-054. This does not claim completion of every earlier cadence, grading or operating-mode proposal.

*(1.0 audit: these open decisions were resolved: CSS by ADR-072, the RCA by ADR-069/071, auto-send by ADR-051's `update_email_autosend` flag.)*

For development only, `cadence.tick` directly invokes idempotent tier transitions when `ESCALATION_LOCAL_MODE` is on and an assessment-driven local execution's stored SLA expires. This deliberately substitutes for running Step Functions Local; it is a deviation from ADR-001 limited to that mode. In cloud mode the sweep does not run this timer: Step Functions and the commit Lambda remain responsible for incident escalation. There is no staging/production runtime for the new operations command in this PR. Cloud integration with the existing worker/platform and default-off flags is required before using those features there.

Evidence photos currently reside in Postgres binary fields, bounded to eight images of five MiB per note. This is a local prototype storage choice; cloud retention, object storage and request/storage budgets remain decisions for that deployment.

**Context.** Operators need a short path from an observation to a recorded note, dashboard link, screenshot or decision. Long evidence pages must not hide the composer. Time-sensitive communications need a bounded opportunity for review without relying on an open browser or indefinite human attention. Specialist help adds knowledge, while tier escalation adds authority. Post-incident analysis needs curated evidence and owned follow-up work, using the same source record as active operations.

**Decision.**
1. **A chronological stream and an accessible composer.** The active workspace shows source events, compact customer/service context, confidence, severity, ownership, pending work and timers. Add to history precedes the Conversation/Evidence tabs and remains available on every case tab; the sticky header links back to it. Secondary details are collapsible. Primary navigation is Assessments, Incidents and Reports; configuration remains secondary. Responsive layout, keyboard access, readable contrast and image descriptions are part of the interface.
2. **Notes and photos are one entry.** Operators can type notes and dashboard URLs, choose/paste/drop bounded image uploads, inspect previews and remove images before posting. Text and photos persist atomically as one immutable source event; invalid photos leave no partial note or orphaned upload. URLs are clickable with escaped surrounding text. Authorized downloads retain attachment identity and content hashes. Evidence views and RCA selections reference the same source entry. Recording an operational action does not execute arbitrary shell commands.
3. **Draft → review window → authorized action.** Communications contain immutable revisions with subject, body, recipients, author and automatic-send authorization. The review deadline and customer communication SLA are separate server-side values. Editing creates a revision without extending those deadlines. Send now and suppress require the expected revision; suppression requires a recorded reason. At expiry the worker sends only a currently authorized revision. Otherwise the message becomes an explicit manual action. New checks/evidence revoke stale automatic-send approval. Delivery records actual timing and SLA outcome.
4. **Server-enforced deadlines.** A durable worker claims queued diagnostic jobs and sweeps communication, specialist and local incident deadlines independently of the browser. Locked state checks serialize send/edit/suppress and prevent duplicate local delivery receipts. Queued work survives restart; abandoned running work becomes a visible failure requiring review/retry. Heartbeat and failure events expose stopped processing. Each deadline item has its own transaction/error boundary, so one failed item does not block other due work. Engine-start retries use persisted exponential backoff (30 seconds to 15 minutes), append one failure event per case, and allow an authorized manual retry to bypass the wait. Browser countdowns present stored deadlines and do not enforce them. Cloud tier transitions continue to use the existing incident engine.
5. **Specialist engagement is not tier escalation.** A responder selects a named specialist or subject area, records why help is needed and selects supporting source events. The handoff records recipients, page time, acknowledgement deadline, acknowledgement and subsequent specialist action. It does not change tier, consume the incident token or pause its SLA. Engagement permits participation, not authority to resolve or escalate beyond the specialist's own role. Late acknowledgement and missed deadlines remain in history.
6. **RCA is a curated projection.** Reviewers select original events for detection, impact, escalation, decision, mitigation, recovery, communication and root-cause evidence. Analysis adds a summary, impact, root cause, contributing factors and detection gaps; selections link back to original events and uploads. A final RCA needs resolution, required analysis and selected evidence. Changing final selections returns the projection to review. Corrective actions have an owner, due date, state and completion verification, with changes appended to history. Export preserves source references rather than detached copies of evidence.
7. **Delivery boundaries are explicit.** The current communication transport is a transactional local outbox with downloadable email previews. Tier and specialist pages are local in-app records. These receipts do not prove delivery to an external mailbox or paging service. Real transports, recipient policies and source accounts require separate authorized configuration. Local fixture checks require development settings and explicit example payloads; sample numbers, recipients and scenarios are invented demonstration data.

**Consequences.**
- Fast notes, linked dashboards and screenshots remain easy to add even when evidence is long.
- Operators can improve or suppress automation while authorized deadlines still progress without a browser.
- The same source history supports active work, chronological replay, communication audit, specialist handoffs, RCA and source-linked reporting.
- Local transactional delivery proves workflow behavior, not remote delivery guarantees. A future external transport needs its own delivery/retry/idempotency design and operational validation.
- Source history and uploads can contain sensitive runtime evidence. They are operational data, not repository fixtures or publication artifacts. Publishing a contribution requires a separate content/history/artifact review; passing tests or a scanner is not publication authorization.

## ADR-056 — `wt`: a development CLI over the API, ahead of the browser and MCP
**Status:** Accepted. Refines ADR-038 (MCP) and ADR-029/030 (derived per-user keys). The CLI is a development tool, not an operations product. *§1's "MCP subset" is superseded by ADR-068: the whole case life cycle goes to MCP.*
*(1.0: the endpoints are `/api/cases/` and `/api/cases/<n>/actions/<name>/`; the workspace is fully on the API.)*

**Context.** Verifying features has meant raw `curl` calls with hand-built headers, or driving Playwright through flows that only need a state check. Both are slow, and neither exercises tier authorization as a particular user without a browser login. Dave has had good results giving other projects their own CLI (`zm`, in `zeromission-cli`). Watch already has the pieces: a DRF API under `/api/`, per-user derived keys, and OAuth access tokens (ADR-038).

**Decision.**
1. **The order we build in: API → CLI → browser → MCP subset.** A feature is drivable through `/api/` and verified with `wt` first, then verified in the browser, then (only where an assistant should have it) exposed as an MCP tool. The CLI covers the whole development surface; MCP stays a curated subset for assistants (ADR-038). A feature with no API is a gap to fill on the server, not something the CLI works around.
2. **`wt` talks to the server's HTTP API only.** It never opens the database or runs `manage.py`, so every call goes through the same serializers, permissions and services as the UI. The one exception is bootstrapping local keys (point 4).
3. **The API accepts user bearer credentials.** A DRF authentication class accepts `Authorization: Bearer` with the ADR-038 `wm_` key or an OAuth access token, alongside session auth. The `wk_` ops-ingest key stays ingest-only (ADR-029). Actions are attributed to the key's user, exactly as in the UI.
4. **Acting as any seeded user is the point.** `wt --as t2a escalate CASE-0000-0042` uses that user's key. `make cli-keys` writes each active user's `wm_` key for the local server to `~/.config/wt/keys.json` (mode 600). For any other server, keys are added by hand from `/ui/settings` (`wt key set`).
5. **Shape, borrowed from `zm`.** Standard library only, Python 3.12+. Global `--server` (`local` by default, or a URL), `--as` and `--json`. `wt api <path>` reaches any endpoint raw. Webhook intake uses the shared secret (the `make dev` value by default, `WT_WEBHOOK_SECRET` overrides). `wt wait` polls until a condition holds, so scripted checks don't sleep blindly.
6. **It lives in this repo, in `cli/`,** as its own package (`uv tool install -e ./cli`), versioned with the API it drives. It has its own tests (`make cli-test`) and sits outside the backend coverage/Sonar gates. If it ever becomes how people operate a cloud estate, it can move to its own repo the way `zm` did.
7. **Named `wt`, not `watch`,** because `watch(1)` (procps) is a standard Unix command.

**Consequences.**
- Verification becomes short, scriptable and per-user: tier denials, optimistic tier conflicts and intake dedupe are one command each.
- The API must catch up with the UI. #60's assessment workflow (communications, specialist engagement, RCA curation) is UI-only today; each piece gets API endpoints when the CLI first needs it.
- A bearer key now carries a user's full API powers, not just MCP's. It is the same principal and the same rotation seed (ADR-030), and `/ui/settings` already treats the `wm_` key as an incident-action credential.
- Deadline-driven behavior still waits on real time. A development clock to fast-forward SLAs is a later decision, not part of this ADR.

**Refinement: the assessment workspace over the API.** `POST /api/assessments/<n>/actions/<action>/` runs any workspace action through the page's own forms and handlers (`operations_ui.WORKSPACE_ACTIONS`), so validation, permissions and history events cannot drift between the API and the page. Callers send plain field names. Fields they leave out get the page's pre-filled values (review windows, the drafted email text, a select's first option), and users are named by username. Alongside it: `POST /api/assessments/` (a responder opens one by hand), the case's communications (show, edit, send, suppress, each pinned to `expected_version`), specialist engagements (respond), corrective actions (update), the RCA (JSON and markdown), outbox, reports, saved checks and subject areas. Automation configuration (policies, rules, dependencies, subject areas) stays page-only for now.

## ADR-057 — Synthetic monitoring lives outside Watch; Watch verifies on demand
**Status:** Accepted. Refines ADR-002 and ADR-054. Catalog and scenarios in `docs/signals-and-outcomes.md`.

**Context.** Watch sits between customers and suppliers (Square for payments, GitHub, inventory providers). Detecting supplier trouble needs continuous synthetic checks. Mature, inexpensive tools (Uptime Robot, Checkly, Grafana synthetic monitoring) already run them from many regions, independently of our own infrastructure.

**Decision.**
1. **Watch receives and assesses; it does not probe.** Continuous synthetic monitoring runs in an external service that sends webhooks to `POST /api/signals/intake`. We prove it with an inexpensive Uptime Robot plan. A prober inside Watch would fail exactly when Watch's own infrastructure is degraded (the ADR-002 argument).
2. **A supplier signal is a question.** A synthetic failure or status-page notice against a supplier fans out to the dependent customers and services (`ServiceDependency`). Each assessment is answered with our own telemetry before anything is promoted (ADR-054).
3. **On-demand verification stays in Watch.** Diagnostics run during an assessment may include an `http` provider: one request, with a timeout, expected status and latency threshold. It is a check in context, never a schedule (#70).
4. **Vendors that can't send our signal shape get thin adapters** into `signals/intake` (#69).

**Consequences.**
- No scheduler, regional probers or uptime history to build or run.
- A monitoring vendor is now a dependency whose silence must itself be detected (#68).
- Recovery and cross-signal correlation become Watch's job (#64, #65), since external monitors send down and up as separate events.

## ADR-058 — Email in and out through SES on a dedicated subdomain
**Status:** Accepted. Refines ADR-055 (the local outbox becomes one transport). Replaces the ServiceNow-hosted intake address over time.

**Context.** People report problems by email. Today that address is hosted by ServiceNow and opens a ServiceNow incident. Watch needs to receive those messages as signals, thread replies onto the assessment they belong to, and send communications that people can reply to. The options were SES on a subdomain, a Google Workspace mailbox read through the Gmail API, or an inbound-parse vendor.

**Decision.**
1. **SES on a dedicated subdomain** (e.g. `watch.<company domain>`) for both receiving and sending. The receipt rule stores the raw message in S3, then a Lambda passes it to the parser. Outbound communications use SES behind the outbox's transport interface. Bounces and complaints arrive via SNS and are recorded in the communication's history. Infrastructure lives in `gotoplanb/platform` as Terraform (#72).
2. **Why not Google Workspace:** reading a mailbox through the Gmail API needs a service account with domain-wide delegation, a much broader grant than Watch needs. SES on a subdomain is isolated: the company's main domain, its mail and the ServiceNow address are untouched, and the only IT dependency is DNS for the subdomain. An inbound-parse vendor would add a third party that sees customer email.
3. **The parser is independent of the transport** (#71): a raw RFC 822 message becomes a new signal, a reply on an existing assessment, or is ignored. It maps senders to customers or suppliers, threads replies (`In-Reply-To`/`References`, or a `[CASE-…]` subject token), dedupes on `Message-ID`, stores attachments as evidence within existing limits, drops auto-replies, bounces and our own mail, and keeps the SPF/DKIM/DMARC verdict on the assessment. It is built and tested locally (`wt email-in message.eml`).
4. **Cutover:** while both systems run, the ServiceNow address also forwards a copy to the Watch address.

**Consequences.**
- Replies to Watch's communications come back to Watch and land on the right assessment.
- Sending reputation is isolated from company mail.
- SES starts in sandbox mode and needs a production-access request before mail reaches real recipients (`cloud` work).
- Customer email and attachments become operational data in S3 and Postgres, under the same retention questions ADR-055 already raises for evidence.

## ADR-059 — Correlate re-fires and recoveries; a recovery never resolves an incident
**Status:** Accepted. Refines ADR-054 and ADR-057. Resolves #64 and most of #67.

**Context.** External monitors (Uptime Robot, Sumo, status pages) report a condition going bad and coming back as separate events with different event ids. Deduplicating on the event id alone opened a second assessment for every re-fire or recovery. A recovery is also tempting to treat as "all clear", but a monitor recovering doesn't prove customers weren't affected while it was down.

**Decision.**
1. **Signals carry an optional correlation key and a state.** The key is the source's stable id for the condition (Sumo's alert id, Uptime Robot's monitor id); the state is `active` or `resolved`. The dedupe key still identifies one delivery; the correlation key spans the condition's life.
2. **A signal for a condition already being assessed attaches to it.** An `active` re-fire is recorded as `signal_repeated` and a `resolved` one as `signal_resolved`, on every assessment still working that key from that source. That means open assessments, plus promoted ones whose incident is still open; a supplier recovery therefore reaches every customer and service it fanned out to. A retried delivery of the same event is recorded once. A `resolved` signal with nothing open opens nothing.
3. **A recovery rechecks; it doesn't conclude.** For an open assessment with a matching policy, a recovery requeues the policy's diagnostics. A "monitoring" assessment closes as no issue only if our own telemetry says so and the policy allows automatic closing. That gives #67 its trigger; a timed recheck remains for conditions that never report recovery.
4. **A recovery never resolves an incident; a responder does.** A recovery on a promoted assessment is recorded as evidence with a note that the incident stays open until a responder resolves it. This rarely adds toil: under ADR-054 most noise stops at the assessment stage, so only confirmed impact reaches an incident. (The one existing automatic resolution is unchanged: ADR-036's T1 triage assistant closes an incident it classifies as a false positive in highway mode, with its decision recorded.)
5. **Correlation is the routing path's job.** `POST /api/signals/intake` correlates. `POST /api/assessments/intake` stores the key but always opens the one assessment it was asked for. Email has no correlation key; it threads by message headers (ADR-058).

**Consequences.**
- Flapping monitors produce one assessment with a repeat history, not a pile of assessments.
- Sources must send a stable key to benefit. Without one, behavior is unchanged.
- Cross-source correlation (a Square status page posting about an assessment opened by our own Sumo alert) is a different problem, still open as #65.

## ADR-060 — One assessment per question across sources; status pages captured as evidence
**Status:** Accepted. Refines ADR-054, ADR-057 and ADR-059. Resolves #65.

**Context.** Our own Sumo alert opens an assessment for customer A's checkout. Twenty minutes later Square's status page reports a payments incident. Before this, Square's notice fanned out into a fresh A/checkout assessment beside the open one: two assessments asking the same question, with the likely cause separated from the symptom. Status pages also have no timestamped permalinks. Once a supplier edits or clears its notice, what it said and when is gone, which matters for later review and for supplier accountability.

**Decision.**
1. **One open assessment per customer and service.** An assessment answers "are this customer's users of this service affected?". A signal for a customer/service scope that already has one still being worked (open, or promoted with its incident open) is recorded on it as `related_signal` evidence instead of opening a second. A retried delivery of the original event is still just a duplicate. Signals with no customer and service never merge.
2. **The attached source's key is taken on.** If the attached signal carries a correlation key, the assessment records it (`AssessmentCorrelation`), so that source's later re-fire or recovery finds this assessment under ADR-059's rules.
3. **Signals may cite a status page** (`evidence_url`; email-in takes the first allow-listed link from a supplier's message). The link is recorded on each assessment at once.
4. **Allow-listed status pages are screenshotted by the operations worker** in headless Chromium (Playwright): one capture per page per burst, filed on every assessment that cited it, with the capture time, the URL it finally landed on and a SHA-256. A failure is recorded, never raised.
5. **Capture is fenced.** Only https hosts on the status-page allow-list (`StatusPage`, configured in the admin; host or subdomain) are loaded. A redirect off the list fails the capture. The browser refuses every request to private, loopback, link-local or reserved addresses, so a signal cannot make Watch fetch internal URLs.
6. **This is evidence capture, not monitoring** (ADR-057). Watch loads a page once, because a signal cited it; it never polls a page on a schedule.

**Consequences.**
- The symptom (our alert) and the likely cause (Square's notice) sit in one history, and Square's recovery reaches the assessment that matters.
- Two genuinely separate problems for the same customer and service share one assessment until one is closed. Accepted: they ask the same question about customer impact.
- The worker needs Chromium: a larger image, and memory while a capture runs (#73 for the cloud image). Locally it reuses the e2e suite's browser build.
- Screenshots are third-party content stored as evidence, under the same retention questions as other evidence (ADR-055).

## ADR-061 — Monitoring assessments recheck on a timer
**Status:** Accepted. Refines ADR-054 and ADR-059. Resolves #67.

**Context.** "Monitoring" means inconclusive, or a supplier still unstable. Under ADR-059 a correlated recovery signal reruns the checks, but many conditions never report recovery (a status-page notice that's simply edited away, a customer email). Without a timer, a monitoring assessment stayed open until someone remembered it.

**Decision.**
1. **Policies set a recheck interval**, `recheck_minutes`: default 30, 0 turns it off, at most daily.
2. **The operations sweep schedules and runs rechecks.** A monitoring assessment with a customer and service, covered by an active policy with an interval, gets a `next_recheck_at`. When it's due, the policy's checks are requeued (`recheck_requested`, by `system:deadline`) and the existing automation decides as usual: promote on breach, close on "no issue" where the policy allows, or stay monitoring and be rescheduled.
3. **A recheck never closes or promotes on its own.** It only reruns the checks; the policy's existing disposition rules decide.

**Consequences.**
- Monitoring assessments resolve themselves when our own telemetry says so, instead of lingering.
- A long supplier outage reruns its checks every interval for as long as it lasts. These are cheap queries against our own telemetry; the interval is the knob.
- Assessments without a policy, or without a customer and service, still need a person to recheck them.

## ADR-062 — Watch notices when a monitoring source goes quiet
**Status:** Accepted. Refines ADR-057 (external monitoring) and ADR-059 (correlation). Resolves #68.

**Context.** ADR-057 puts synthetic monitoring in external services, which only send webhooks when something changes. An expired plan, a deleted alert contact or a broken webhook therefore looks exactly like "all is well", and nothing would tell us alerts had stopped arriving.

**Decision.**
1. **A `MonitoredSource` names a source whose silence matters**, with a `max_silence_minutes` limit and its own random token. It's configured in the admin.
2. **Sources prove they're alive.** `GET` or `POST /api/heartbeats/<token>` (the token in the path is the credential, so a monitor that can only poll a URL can use it: Uptime Robot polls it as an ordinary monitor, Sumo can call it from a scheduled search). Any signal carrying that source's name also counts.
3. **Silence opens an assessment.** The operations sweep flags a source quiet past its limit once per silence, opening "<source> has gone quiet" (source `watch`, correlation key `silence:<source>`). It's unscoped, so no policy disposes of it: a person checks what might have been missed.
4. **The next sign of life records the recovery** on that assessment as a resolved signal (ADR-059). A person closes it.
5. **`wt heartbeats`** lists watched sources and their state.

**Consequences.**
- A dead alert path becomes visible within the source's limit, instead of at the next real outage.
- A heartbeat proves the monitor is checking, not that its alert webhook works end to end. Pairing the heartbeat with a periodic test alert would close that gap; not done now.
- Anyone holding a heartbeat token can fake liveness for that source, masking a silence. Tokens are random and per source; the risk is limited to hiding one monitor's outage.

## ADR-063 — An on-demand HTTP check as a diagnostic
**Status:** Accepted. Realizes ADR-057 point 3. Resolves #70.

**Context.** ADR-057 keeps continuous monitoring outside Watch but keeps on-demand verification inside: while assessing, a responder or policy should be able to ask "is Square's API answering right now?" Diagnostics only queried our own telemetry (Prometheus, Sumo).

**Decision.**
1. **A diagnostic rule can use the `http` provider.** Its query is the URL; `minimum_samples` is how many requests to make now (1-10); the value is the percentage that failed (4xx/5xx, timeout or connection error), so `above 0` means any failure breaches. Redirects aren't followed. It runs like any saved check: from a policy, or `wt do … query rule=N`.
2. **It runs when asked, never on a schedule.** It's a check in context, not a monitor (ADR-057).
3. **It's fenced.** https only (http in local development); the host must resolve only to public addresses; template variables (filled from signal data) may not appear in the host, checked both when the rule is saved and when it runs.

**Consequences.**
- An assessment can record a supplier endpoint's state at that moment as evidence, next to our own telemetry.
- A few requests is a spot check, not an availability measurement; the result says so through its sample count.
- DNS can change between the address check and the request (rebinding). Accepted for a feature whose URLs are configured by T2+ responders.

## ADR-064 — Maintenance windows hold automatic promotion, not signals
**Status:** Accepted. Refines ADR-054, ADR-060 and ADR-061. Resolves #66.

**Context.** Planned work, by a supplier (Square's scheduled upgrade) or by us, produces alerts that are expected. Paging people for them is noise, but dropping them is wrong too: the work can hurt customers more than planned, and that's exactly when we need to notice.

**Decision.**
1. **A maintenance window is a scope and a time range**, with a reason. The scope is a supplier, and/or a customer and service. A supplier window covers every customer/service that depends on that supplier (`ServiceDependency`), including signals from our own monitoring. A window scoped to nothing matches nothing. Any responder can plan one (UI admin, `POST /api/maintenance/`, `wt maintenance add`), for at most 7 days.
2. **Signals still flow.** In-scope signals open or attach to assessments as usual; each assessment notes the window once (`maintenance_window`).
3. **Automatic promotion is held while the window lasts.** If a policy's checks find degradation inside a window, the assessment goes to monitoring instead of promoting, with its recheck set for just after the window ends (ADR-061), when the normal rules decide.
4. **People are never held.** A responder can promote at any time, inside a window or not.

**Consequences.**
- Planned work stops paging people while its effects stay visible and get rechecked.
- Real impact during maintenance waits until the window ends to promote automatically; a long window with real harm needs a person to promote. Windows are capped at 7 days for this reason.
- Windows are entered by hand. Picking them out of a supplier's maintenance email automatically is a possible follow-up.

**Amended 2026-11-28 (Dave): visible, and endable.**
5. **A window is a third party's planned work; ours is race mode.** A window names the supplier or customer doing the work (a service only narrows it); a service-only window is refused, pointing at race mode. Our own releases and planned work are race mode (ADR-053), even when we tell customers "this is our maintenance window": for us, our own change is when healthy must be proven, not when alerts are expected. So a window isn't an operating mode either: it is scoped, and runs during highway or race alike. When a vendor's window overlaps our release, both bars show, which is the point. A global "maintenance mode" would also quiet the unrelated outage that starts during a supplier's upgrade, the failure this ADR exists to avoid.
6. **But it's shown like one.** While any window is in effect, every page shows a maintenance strip under the mode band (scope, end time, and how many more). The mode page has the windows: list, plan, end.
7. **Ending early.** Any responder can end a window now, or cancel one that hasn't started (`maintenance.end`, the one implementation behind `POST /api/maintenance/<id>/end/`, `wt maintenance end`, MCP `end_maintenance` and the mode page). The window keeps its row with `ended_by`, and its end becomes that moment. Assessments it was holding are rechecked right away and their history says who ended it.

## ADR-065 — Thin adapters for vendors that can't send Watch's signal shape
**Status:** Accepted. Refines ADR-057 and ADR-064. Resolves #69.
*(§3 amended by ADR-073: Sumo playbooks call `/api/signals/sumo`.)*

**Context.** `POST /api/signals/intake` expects Watch's own shape and secret header. Sumo Logic can template both. Uptime Robot can send custom headers and a templated JSON body, but its up/down state is its own `alertType` code. Alertmanager and Grafana send their own fixed payload and can only authenticate with a bearer token. Atlassian Statuspage (used by Square, GitHub and many suppliers) sends its own payload and can't send headers at all.

**Decision.**
1. **One adapter per vendor format, each a pure translation into the core path** (`incidents/adapters.py` → `automation.receive_signal`), so routing, fan-out, correlation, maintenance and evidence capture behave exactly as for any signal:
   - `POST /api/signals/uptimerobot`: alertType 1 → active, 2 → resolved, 3 (SSL/domain expiry) → active; the monitor id is the correlation key; scope from the webhook URL's query string. A payload with unfilled `*variables*` is refused with a pointer to Uptime Robot's Send Test.
   - `POST /api/signals/alertmanager`: one signal per alert; `firing`/`resolved`; the fingerprint is the correlation key; `customer`/`service`/`supplier` labels set the scope.
   - `POST /api/signals/statuspage/<token>`: incidents and component updates become supplier signals citing the supplier's page (screenshotted under ADR-060); `resolved`/`postmortem` and `operational` are recoveries; **scheduled maintenance creates or updates a maintenance window** (ADR-064), keyed by the supplier's incident id, and a `completed` notice ends it.
2. **Authentication.** Adapters accept the intake secret as `X-Watch-Webhook-Secret` or `Authorization: Bearer`. Statuspage can't send either, so each allow-listed status page carries its own random webhook token, used in the URL; it both authenticates and names the supplier.
3. **Sumo needs no adapter**; the signals guide gives its template, along with Uptime Robot's.

**Consequences.**
- The common monitoring sources connect without glue code of our own outside Watch.
- Vendors change payloads. Each adapter is small, tested against the documented shape, and refuses what it doesn't understand with a 400 rather than guessing.
- A Statuspage webhook token in the wrong hands can inject signals for that one supplier, or announce fake maintenance that holds automatic promotion for its scope (capped at 7 days, and never holding a person). Tokens are random per page and visible only in the admin.

## ADR-066 — Production telemetry goes to Sumo Logic, Grafana Cloud as a cross-check; Grafana IRM delivers pages
**Status:** Accepted; IRM paging (§5) and the schedule copy (§7) built and verified 2026-11-20/23; the Sumo export is `cloud` work. Amends ADR-016 §2 (prod's vendor), ADR-013 (paging provider), ADR-012 (where the on-call schedule lives) and ADR-026 (which trace store reads Watch's own prod telemetry).

**Context.** ADR-016 left prod's last hop as "a managed vendor (Grafana Cloud / Datadog / Sumo)" and its amendments assumed Grafana Cloud. Sumo Logic is what work already runs, so that is where prod telemetry is most useful. ADR-013 pages through ntfy, which has no on-call schedules, acknowledgement or phone/SMS escalation. Grafana's open-source OnCall was archived on 2026-03-24; Grafana Cloud IRM replaces it.

**Decision.**
1. **Local is unchanged.** The app sends OTLP to the local Alloy, which exports to the local Watchtower (Grafana, Tempo, Loki, Prometheus). Staging still exports to the Watchtower platform slice (ADR-018).
2. **Prod's gateway exports to Sumo Logic**, through a Sumo hosted collector's OTLP/HTTP source (traces, metrics and logs), with its token held by the gateway (ADR-016 §3). Sumo is the system of record for prod telemetry.
3. **Grafana Cloud stays supported as a second destination.** The same gateway can fan out to Grafana Cloud as well, so prod data can be read in the same Grafana views used locally and in staging, and the two vendors can be checked against each other. It is a gateway setting, off unless enabled. The app still names no vendor (ADR-016 §1).
4. **Session Check reads Watch's own prod telemetry from Sumo** (`TRACE_STORE_PROVIDER=sumologic`, ADR-026); `grafana_cloud` remains available.
5. **Pages are delivered through Grafana IRM in deployed environments.** Watch still decides who is paged and when (tiers, SLAs, on-call shifts: ADR-007, ADR-012); IRM delivers the page (app push, SMS, phone) and records the acknowledgement. Watch posts to an IRM **formatted webhook** integration through the existing `notify` seam (`PAGING_PROVIDER=grafana_irm`, `GRAFANA_IRM_WEBHOOK_URL`): one alert per incident and tier (`alert_uid`), `state: ok` when the incident leaves that tier (escalated or resolved), so IRM groups and resolves with no template setup. The payload also carries `tier`, `incident`, `assignee` and `environment`. The integration has one route per tier (`payload.tier == "T2"`), each to an escalation chain that notifies that tier's IRM schedule (§7), so IRM pages whoever its own schedule says is on call. Those chains only notify; they don't escalate on their own, so there is one clock, Watch's. ntfy stays the local provider. *Built 2026-11-20 (`incidents/notify.py`, `services.page_alert`/`clear_page_on_tier_exit`), unit-tested against the documented payload. Verified live 2026-11-23 against a Grafana Cloud IRM stack configured as code (`~/grafana-iac/watch/`): a T1 page reached the T1 schedule's on-call user, a repeat page joined the same group, and the clears on escalate and resolve resolved each tier's group.* **An empty IRM schedule pages nobody:** IRM skips the notify step and leaves the group firing. Watch can't rely on IRM to catch a gap, so the schedule copy (§7) has to show the gap in Watch (ADR-012).
6. **Watch's own health alerts go to IRM directly** (from Sumo or Grafana alerting), not through Watch, so an outage of Watch still pages someone.
7. **IRM's schedules are the system of record for who is on call; Watch keeps a read-only copy.** The reason is the dead man's switch: when Watch is down, IRM must still know who to page, so the schedule can't live only in Watch. Decided 2026-11-20.
   - One IRM schedule per tier, configured by id. The operations worker pulls each schedule's final shifts from now to two weeks out through the IRM app's plugin API (`GET <stack>/api/plugins/grafana-irm-app/resources/schedules/<id>/filter_events/?type=final&date=<today>&days=14`, authenticated with a Grafana service-account token). The public OnCall API (`/api/v1/schedules/<id>/final_shifts`) doesn't work on a stack running the new IRM app (403 without an instance id; `final_shifts` is 404 on the plugin path), as found in `~/grafana-iac`, every few minutes, and replaces the copied future shifts in `OnCallShift` (marked as copied from IRM). Past shifts are left as they were, so history isn't rewritten by later schedule edits.
   - IRM users are matched to Watch users by email. A shift whose person has no Watch account is skipped and reported; that time counts as a gap in Watch, so the incident stays unassigned (ADR-012). The page itself is unaffected: IRM routes it by tier to its own schedule.
   - When the sync is on, shifts can't be edited in Watch; changes are made in IRM. Locally, with no IRM, shifts stay editable in Watch as today.
   - If IRM can't be reached, Watch keeps using its last copy, and the sync reports in as a monitored source (ADR-062), so a stale copy opens an assessment instead of failing silently.
   - *Built 2026-11-23 (`incidents/irm_schedule.py`, migration 0034, `manage.py sync_irm_schedule`).* Configured by `GRAFANA_IRM_URL`, `GRAFANA_IRM_TOKEN` and `IRM_SCHEDULE_IDS=T1:<id>,T2:<id>,T3:<id>`; with any of them unset the copy is off and shifts stay editable. The operations sweep syncs every `IRM_SYNC_INTERVAL_SECONDS` (default 300), reading `IRM_SYNC_DAYS` (default 14) ahead. Copied rows carry `source="irm"` and IRM's rotation id. All tiers are read before any is written, and each tier's shifts that haven't ended are replaced in one transaction; an in-progress shift is rewritten with its original start, and ended ones are kept. IRM returns a daily rotation as one event per day, so back-to-back events for the same person and rotation are joined. Gap and empty events carry no one. The first successful sync creates the `irm-schedule` monitored source (silence limit: three intervals, at least 15 minutes). The Schedule page and the admin are read-only while the copy is on. Verified live against the test stack's T1 rotation.

**Consequences.**
- Prod data lands where the team already looks; Grafana Cloud stays one setting away, which also keeps the vendor swap from ADR-016 honest.
- Two ingest bills if the cross-check is left on; it's meant to be turned on deliberately.
- IRM brings real on-call delivery and acknowledgement; with schedules owned there too (§7), who is on call survives an outage of Watch.
- The replica can lag IRM by up to one sync interval, and someone in IRM with no matching Watch account can't be assigned.
- The plugin API is IRM's internal API, not a documented public one, so it can change without notice; the sync is small and isolated so a change is one function. The `filter_events` shift shape was confirmed against a live rotation on 2026-11-23.
- None of this works without a Sumo account, a Grafana Cloud stack and IRM, so the build work is labelled `cloud` and lands mostly in the platform repo.

## ADR-067 — AWS Emulator as an opt-in local target, re-checked as it grows
**Status:** Accepted. Complements ADR-010 (local escalation engine); doesn't replace it.

**Context.** AWS released a local emulator of its APIs in November 2026: one HTTPS endpoint, state in memory, generated from AWS's API models and scored per release against published fidelity tests. It ships several releases a day and is expected to grow. A trial on 2026-11-23 (v1.0.587) found that from the host it is faithful where we tried it (SQS; Step Functions task tokens, real-time `TimeoutSeconds`, execution-role trust), but its Python Lambdas run in an embedded RustPython with no compiled packages, no TLS and no network beyond the emulator. Watch's escalation Lambdas are Django talking to Postgres, so they can't run there. It has no Terraform fidelity tests, and CloudFormation passes about 27%.

**Decision.**
1. **Opt-in, outside the loops that gate work.** `make emulator-up` / `emulator-down` / `emulator-test` / `emulator-probe` (`local/aws-emulator/`). It isn't part of `make dev`, `make integration`'s required services or the pre-commit gates.
2. **Pinned version, telemetry off.** The image is built from AWS's versioned package (`EMULATOR_VERSION` in the `Makefile`) and bumped on purpose; published on 127.0.0.1 only.
3. **Used today for the SQS worker path** (`QUEUE_PROVIDER=sqs` + `run_sqs_worker`: run and delete, and redrive to a dead-letter queue), which otherwise runs only in AWS (#61). Tests are marked `emulator` and skip when it isn't running.
4. **Step Functions Local + `run_lambda_shim` stay** for the real escalation engine (ADR-010).
5. **Re-check after upgrades,** especially after an AWS launch: `make emulator-probe` deploys a probe function and prints READY when Python Lambdas run on CPython with TLS and can reach Postgres on the host. READY reopens this ADR: replacing Step Functions Local and the shim, and reproducing #57 locally.

**Consequences.**
- Cheap to keep: about 2 GB of memory while running, nothing when stopped.
- Two local Step Functions implementations could disagree; the emulator isn't used for escalation tests until the probe says READY.
- A test that passes on the emulator says the code matches the emulator, which is close to AWS where its fidelity tests pass; for APIs that matter, AWS remains the last word.

## ADR-068 — A case's whole life cycle can be done over MCP
**Status:** Accepted (2026-11-28, Dave). Supersedes ADR-056 §1's "MCP subset" and the curated-subset stance of ADR-038 for case work. Refines ADR-056 (build order). Applies to #76 (the case model) and #79 (the RCA review stage).

**Context.** The primary user is the T2 SRE (`docs/design/foundations.md`), and much of their work happens while talking to Claude or Codex, which acts on Watch through MCP. MCP was designed as a curated subset: today it covers listing and reading incidents, acknowledge, escalate, resolve, session checks and race mode. Assessments, evidence, communications, specialists, promotion and the RCA aren't reachable, so a conversation has to stop and send the person to the browser.

**Decision.**
1. **Design principle: 100% of a case's life cycle can be done solely over MCP, with the human and the AI collaborating.** From a signal arriving to the case closing: assessing (notes, evidence, checks, hypotheses, conclusions, monitor, close, promote), incident (acknowledge, escalate, resolve, communications, specialists), review (RCA sections, drafts, comments, per-section approval, finalize, corrective actions, exports), plus race mode. The browser is never required.
2. **Build order becomes API → `wt` → MCP → browser.** A case action isn't done until it works over MCP. The browser is for seeing the whole case at once and for the paged moment on the phone.
3. **Same rules, same person.** MCP calls run as the user (ADR-038 OAuth / `wm_` key) through the same services and tier checks as the UI. The history records the actor as the person via their assistant ("maya via claude"), so it stays clear who decided.
4. **Conversation-shaped tools.** Tools return the updated case state and what's left to do, and offer bulk forms where a person would speak in bulk ("approve every section that's ready"), reporting what was skipped and why.
5. **Kept honest by a test.** A contract test lists every case life-cycle action and fails if one has no MCP tool. Adding a case action without its tool breaks the build.
6. **Out of scope for now:** admin configuration (policies, dependencies, timers, users). It stays API and UI, and can be added to MCP later by its own decision.

**Consequences.**
- MCP grows from a handful of tools to the full case surface. Tool design (names, shapes, state returned) is now product design, reviewed like the UI.
- The case model (#76) should land first, so the tools are built once around `case`, not twice around assessment and incident.
- A bearer token reaches the whole case life cycle, as the API already allows (ADR-056 consequence). The per-user, revocable OAuth tokens and key rotation (ADR-030/038) carry that weight.

**As built (2026-11-28).**
- **38 tools** at first in `incidents/mcp_server.py` (59 at 1.0, with the ADR-050/051/053/064/071/073 additions), replacing ADR-038's nine:
  - **Assessing:** `open_case`, `add_evidence`, `run_check` / `list_saved_checks`, `attach_evidence` (base64), `conclude`, `monitor`, `close_no_issue`, `set_severity`, `take_ownership`, `retry`.
  - **Incident:** `promote`, `acknowledge`, `escalate`, `resolve`, `record_action`, `draft_communication` / `edit_communication` / `send_communication` / `suppress_communication` / `list_communications`, `engage_specialist` / `list_subject_areas` / `respond_to_engagement`.
  - **Review:** `mark_for_review`, `get_rca`, `update_rca`, `curate_rca`, `add_corrective_action`, `update_corrective_action`.
  - **Throughout:** `add_note`, `link_cases`, `list_cases`, `get_case`, plus the session check and race-mode tools.
- **One code path:** the tools call `operations_api.perform_action` / `perform_communication`, the same form, handler and permission check the page and `/api/cases/` use, so the three can't drift.
- **Conversation-shaped replies:** each action returns the case as it now stands, the history entries it added, and `next` (what a responder would usually do at that stage).
- **The contract test** (`test_mcp_lifecycle.py`) checks that every workspace action, communication action and `/api/cases/` action maps to a registered tool (`mcp_server.LIFECYCLE_TOOLS`). It also drives one case from a hand-opened signal to a T3-finalized RCA using MCP tools only.
- The #79 RCA review tools were added the same way (ADR-071).

## ADR-069 — One case: assessment, incident and RCA are stages of one record
**Status:** Accepted (2026-11-28, Dave). Resolves #76 (spec-gap). Supersedes ADR-031's standalone `Rca` and the assessment/incident split of ADR-054 (its decisions about signals, assessment and promotion stand; only the storage changes). Builds with ADR-068 (MCP for the whole case life cycle), #77 (timers) and #79 (the RCA review stage).

**Context.** One occurrence is stored as an `Assessment`, a separate `Incident` linked one-to-one on promotion (or alone, for direct intake), two timelines (`AssessmentEvent`, `TimelineEvent`) plus `Transition`, and two RCA models (`RcaProjection` and `Rca`, joined by `RecordLink`). It gets two numbers and two detail pages. Conceptually it's one case whose stage decides the rules and who mostly works it (`docs/design/foundations.md` §2).

**Decision.**
1. **One `Case` table with a `stage`:** `assessing → incident → review → closed`, plus an `outcome` for how it closed (no issue, resolved, …). Its columns are the union of today's assessment and incident. Incident-only fields (tier, SLA deadline, task token, execution ARN, `acknowledged_at`) stay null until the case reaches `incident`. Promotion is a stage change on the same row. Direct intake creates a case at `incident`.
2. **One number for life: `CASE-0000-0151`.** The stage is a badge, not an identity.
   - *Amended 2026-11-28:* the number is eight digits in two groups of four (`numbering.format_number`). People say the last group ("case one fifty-one"); the first group keeps it unique past 9,999 cases. The counter has no cap, so past 99,999,999 the first group grows. Every lookup (API, `wt`, MCP, UI search, email subject tokens, links) goes through `numbering.canonical`, so `CASE-151`, `CASE-0151` and `CASE-0000-0151` are the same case. *Tradeoff:* longer to read than four digits, but the width never changes in practice, so text sorts and exports keep working.
3. **One history:** an append-only `CaseEvent` replaces `AssessmentEvent` and the case use of `TimelineEvent`. `Transition` stays the engine's audit table (the commit Lambda is still its only writer, ADR-007/010), now pointing at the case, and renders inline in the history.
4. **Review is chosen, not automatic.**
   - A case enters `review` on resolve only when it's **marked for review**.
   - Anyone at T2 or T3 marks it, at any time while it's an incident, or with "Resolve and review".
   - **Escalation to T3 marks it automatically.** Only T3 can clear that mark.
   - A closed case can be sent to review later by T2 or T3.
   - Without the mark, resolve goes straight to `closed`.
5. **The RCA is the review stage of the case** (#79): sections with their own states, AI drafts, T3 per-section approval, finalize, and internal/external exports. `RcaProjection`, `CuratedEvent`'s assessment link and the standalone `Rca` are replaced.
6. **Children point at the case:** communications, evidence, specialists, diagnostics, pages, triage decisions, corrective actions, correlations. **Problems stay their own record**, linked to cases through the generic `RecordLink` (ADR-031).
7. **Idempotency (ADR-009) carries over:** the dedupe partial unique index covers open cases (stage `assessing` or `incident`).
8. **Breaking changes are fine.** Watch is pre-1.0 and has no outside users. `/api/incidents/` and `/api/assessments/` are replaced by `/api/cases/` with stage filters, with no aliases. `wt`, MCP (ADR-068), the status page, webhook event names (`case.*`), IRM payloads, seeds and reports move with it. No data migration: migrations are rewritten for the new model and local databases are reset and reseeded; staging is recreated as usual.

**Consequences.**
- One page, one number, one history; promotion no longer changes pages. The #75 redesign builds on this.
- The escalation engine's behavior is unchanged, but its input and handlers move from incident to case (`caseId`), and a guard makes the tier actions apply only at `stage=incident`. The ASL and the Lambdas change in lockstep with platform.
- A wide `Case` row: the null incident columns are the price of no joins. If the review fields grow large they can move to a one-to-one `CaseReview` without changing the model's meaning.
- Every local database is wiped once.

**As built (2026-11-28, branch `case-model`).**
- **Model:** `Case` (`incidents/models.py`) with `stage`, `outcome`, `assessment_status` (the assessing sub-state), the incident fields, and `needs_review` / `review_marked_by_t3_escalation`. Migrations were rewritten as one `0001_initial`.
- **History:** `CaseEvent` replaces `AssessmentEvent`. `Transition` points at the case; each one also writes a `lifecycle_transition` history line, which `services.timeline()` folds into the Transition. A handoff brief is a pending entry answered by a `handoff_ready` or `handoff_failed` entry (the history stays append-only).
- **One action path:** `services.act()` is the single acknowledge / escalate / resolve implementation for the API, the UI and MCP. `services.set_review()` applies the §4 review rules.
- **One intake path:** direct intake (`intake.open_incident`) and promotion both start the engine through `assessments.start_engine`, which also pages T1.
- **Paging:** when paging is off locally, every case gets an in-app page record.
- **API:** `/api/cases/` with `ack`, `escalate`, `resolve` and `review` actions, plus filters `stage` (including `open`), `current_tier`, `assessment_status` and `outcome`. Intake endpoints keep their paths and return `cases`.
- **Events:** `case.opened`, `case.promoted`, `case.escalated`, `case.resolved`, `case.triaged`. The ASL and Lambdas use `caseId`; the deployed copy in platform must follow before the next deploy.
- **Clients:** MCP tools `list_cases`, `get_case`, `acknowledge`, `escalate`, `resolve`, `add_note`, `mark_for_review`; the rest of the ADR-068 case surface follows. `wt` has `cases`, `review` and `wait --stage`, plus `incidents` and `assessments` as stage shortcuts.
- **UI:** every case, however it was opened, has one case page (ADR-072 §7); `/ui/cases/<id>/` and `/ui/incidents/<id>/` both open it. The standalone RCA pages are gone.

## ADR-070 — Timers in one catalog, with highway and race values
**Status:** Accepted (2026-11-28). Resolves #77 (spec-gap). Realizes ADR-053 §4's mode-aware deadlines (the tier limits move to `TimeoutSecondsPath`); refines ADR-007 (tier SLAs are no longer deployment env vars), ADR-061 (recheck), ADR-055 (communication windows) and ADR-052 (specialist acknowledgement).

**Context.** Watch runs on deadlines at every stage of a case: automation works an assessment, but timers force what must happen anyway, such as an email going out or T2 being paged. Those timers lived in four places (env vars, per-policy fields, form defaults, code), none had a race value, and nothing pulled T2 into an assessment that sat unresolved.

**Decision.**
1. **One catalog** (`incidents/timers.py`): each timer has a key, a name, its stage, what fires when it runs out, and a **highway and a race value**.
   - **Assessing:** `assessment_sla`, `recheck`, `communication_sla`, `review_window`.
   - **Incident:** `tier_sla_t1..t3`, `specialist_ack`.
   - **Review:** `rca_to_t3`, `external_rca` (used by #79).
   - Values live in the `Timer` table, seeded from the catalog.
2. **One read path:** `timers.seconds(key, policy=None)` in the current mode. Nothing reads a deadline any other way.
3. **Policy overrides** (Dave's open question, decided by default here; revisit freely): a policy's existing communication SLA, review window and recheck fields override the **highway** value for its scope, and blank uses the catalog. **Race mode never loosens a timer:** it takes the shorter of the override and the race value.
4. **Assessment SLA** (20 min highway / 10 race, set when the case opens): if the case is still assessing when it runs out, the operations sweep pages the T2 on call once, assigns the case to them, and records `assessment_sla_expired`.
5. **Changes apply at the next boundary.** Running deadlines are never rewritten (ADR-053 §4).
   - **Tier limits in the real engine:** each tier's wait reads its timeout at tier entry (`TimeoutSecondsPath`). T1's comes from the start input, T2's and T3's from the commit Lambda's result. `record_token` stores that same value, so the deadline Watch shows is when the engine escalates.
6. **Admins edit, with a reason.** The Timers page (`/ui/timers/`), `POST /api/timers/<key>/` and `wt timer` all require one. Every change is a `TimerChange` row (who, old → new, why).
   - **Reading is open to all:** `wt timers`, `GET /api/timers/`, and the MCP tool `get_timers`. Changing timers stays out of MCP, as admin configuration (ADR-068 §6).

**Consequences.**
- One place to see and tune every deadline, and race mode finally changes them.
- **Engine compatibility:** the ASL now needs `slaSeconds` in the start input and in the commit result. Deploy watch and platform's copy of the ASL together, as with ADR-069.
- `SLA_T*_SECONDS` / `TIER_SLA_SECONDS` are removed.

## ADR-071 — The RCA review stage: sections, T3 approval, exports
**Status:** Accepted (2026-11-28, Dave). Resolves #79. Builds on ADR-069 (the RCA is the case's review stage) and ADR-068 (API and MCP first). Supersedes ADR-055's single-state RCA ("final needs a summary, root cause and evidence").

**Context.** The #75 mockups showed the RCA as reviewed section by section: AI drafts a person checks, T3 approval per section, and a partner export. Dave asked for all of it in v1, workable entirely over MCP, including "apply and approve everything that's ready" in one step.

**Decision.**
1. **Ten sections, each with a state.**
   - The sections: summary, impact, timeline, root cause, five whys, contributing factors, detection gaps, escalation correctness audit, defect classification, corrective actions.
   - The states: `empty → ai_draft → drafted → changes_requested → approved`.
   - `RcaSection` and `RcaComment` hold them. `RcaProjection` becomes the header: state, sent to T3, who finalized, legal clearance. Curated evidence (`CuratedEvent`) stays.
2. **Who does what.** Anyone at T2 or T3 drafts, edits, comments, curates, applies AI drafts and sends the RCA to T3. **Only T3** approves, requests changes and finalizes. Editing an approved section returns it to drafted.
3. **AI drafts are proposals.** One model call asks for exactly the section headings, and the reply is split into a draft per section. Drafts fill only empty sections and wait as `ai_draft` ("check it") until applied.
4. **Bulk where a conversation would be.** `apply` and `approve` take a list of sections or `all`, and report what they skipped and why ("changes requested; edit it first", "AI draft not applied yet").
5. **Finalize** needs every section approved and the incident resolved (409 with the blocking sections otherwise). It closes the case. A final RCA is locked.
6. **Exports** are PDFs (ReportLab, pure Python):
   - **Internal** has everything.
   - **External** (the partner version) keeps to summary, impact, timeline, root cause and corrective actions. It leaves out the escalation audit, the five whys and owners' names. It needs the RCA final and **legal clearance** recorded by T3 or an admin.
   - Every export is a history entry.
7. **One rule set, four ways in:**
   - the service `incidents/rca.py`
   - `/api/cases/<n>/rca/...` (sections, comment, request-changes, draft, apply, approve, send, finalize, legal-clearance, export)
   - MCP tools (`draft_rca`, `apply_rca_drafts`, `edit_rca_section`, `comment_rca_section`, `approve_rca_sections`, `request_rca_changes`, `send_rca_to_t3`, `finalize_rca`, `record_legal_clearance`, `export_rca`)
   - `wt rca <case> <verb>`, and the RCA tab's review panel.
   - The ADR-068 contract test covers the new endpoints.
8. **Deadlines come from the timer catalog (ADR-070):** RCA to T3 (24h) and the external RCA (48h), counted from resolve.

**Consequences.**
- An RCA can be driven end to end in a conversation, and T3's sign-off is per section and explicit.
- Old RCA text in local databases was dropped by the migration (reseed); seeds now leave their example RCAs with T3.
- Names in free text aren't scrubbed from the partner PDF. Writers keep the external sections plain, and legal clearance is the check.
- The PDF is deliberately plain. #75 can restyle it.

## ADR-072 — The /ui/ theme: Instrument tokens, compiled by the Tailwind standalone CLI
**Status:** Accepted (2026-11-28, Dave). Resolves the build part of #75. Builds on ADR-039 (Tailwind utilities, no hand-written CSS) and ADR-011 (the server-rendered /ui/). Replaces the Tailwind browser runtime and `operations.css`.

**Context.** The /ui/ grew page by page: Tailwind's browser runtime plus a hand-written stylesheet of `watch-*` classes, with slate/indigo colors chosen per page. #75 asked for a holistic theme before more end-to-end tests, designed foldable-first for the iPhone Duo. The design session produced Direction A, "Instrument" (`docs/design/mockups/instrument/`). Dave chose it with the Tailwind standalone CLI (no Node) and no dense variant.

**Decision.**
1. **Tokens, not colors.** `backend/theme/tailwind.config.js` is the Instrument config. It sets surface/panel/raised/line/ink/muted/accent, `status-*`, `tier-*`, `sev-*`, `actor-*` and `race-*` as CSS variables, so one class list renders dark or light (`<html data-theme>`). Each meaning has one token. Race mode is a `race:` variant keyed off `<html data-mode>`, not a theme.
2. **Breakpoints.** The screens are `inner:` (640px, the unfolded Duo) and `desk:` (1024px). The same widths are available as container queries, and the case page lays out by its container (`@container`), not the device.
3. **Build.**
   - `make css` runs `scripts/tailwind.sh`, which downloads the pinned v3.4.17 binary for the platform into `.bin/`, verifies its release checksum, and compiles `backend/incidents/static/incidents/watch.css`.
   - The compiled file is committed, so dev, CI and images need no binary.
   - `make css-check` and the pre-commit hook fail when the templates and the compiled CSS disagree.
4. **No CDN.** The CSP is now `script-src 'self' 'unsafe-eval'; style-src 'self' 'unsafe-inline'`. `unsafe-eval` stays for Alpine; `unsafe-inline` styles stay for the one `[x-cloak]` rule. The theme bootstrap is a static file (`theme.js`), not an inline script.
5. **Recipes, so pages agree.** `incidents/ui.py` holds one class string per kind of element (button, secondary button, input, card, table, tab, pill…), exposed to templates as `{{ ui.<name> }}` and applied to form widgets by `|styled`. The `watch_ui` builtin tags draw pills (`{% pill value %}`), the stage track and actor colors from one map. The CLI scans these `.py` files, so their classes compile.
6. **The case page** is one layout for every stage:
   - It has a header with the stage track and pills, and one clock per stage (the assessment SLA, the tier limit, the review state).
   - Narrow (the folded Duo) is clock, history, then composer, with a sticky two-thumb bar (Acknowledge / Escalate).
   - From ~38rem (the unfolded Duo) it's two panes: history and composer on the left, the case panel (clock, actions, communications, assessment, decisions) on the right.
   - History lines are colored by actor: human, AI (✦) or system.
7. **One case page for every intake path.**
   - A case opened straight at the incident stage (webhook, `wt intake`) uses the same page as an assessed one. `/ui/incidents/<id>/` and `/ui/cases/<id>/` both open it.
   - Its stage track shows assessment as skipped, and an "Opened as an incident" card replaces the empty assessment card.
   - The old incident page and its HTMX routes are gone (`body/`, `note/`, `ack/`, `escalate/`, `resolve/`).
   - **Actions:** acknowledge, escalate (reason optional) and resolve (what fixed it) are one panel for everyone at the case's tier or higher (ADR-008).
   - **Handoff brief:** it leads the page as "Why you", and a pending brief polls `/ui/cases/<id>/handoff/` until it's written.
   - **Annotations and links** live on the history lines and in the case panel.
   - **Cloud mode:** escalate and resolve commit asynchronously. The page waits on the state it's leaving (`?awaiting=`) and reloads when the commit lands.
   - **Following changes:** the page reloads itself within seconds when anyone (a teammate, `wt`, MCP) adds to the history. Your own actions post and redirect.
8. **The public status page** (`frontend/`, ADR-011/005) is plain HTML and one small module.
   - **No React, no CDN.** It used to load React and `htm` from esm.sh and Tailwind from its Play CDN at runtime; a status page has to render when everything around it is down.
   - **Styling:** `make css` also compiles `frontend/status.css` from the same tokens, so it matches the app in light and dark. `css-check` and the hook cover it.
   - **Unchanged:** the deploy (`~/platform` `deploy-frontend.sh` copies the directory and pins `window.WATCH_API`), and its behavior (SSE with a polling fallback, the three-state honest banner, the anonymous report/check form).
   - **Tests:** they assert `#banner[data-state]`, not colors.
9. **Light and dark.** The system preference is the default, and the header's ◐ switch saves the viewer's choice in the browser.
10. **The app serves its own static files** (amended 2026-11-29). The theme, htmx and Alpine are files under `/static/`, not a CDN, so something in the cloud has to serve them.
    - **WhiteNoise** runs straight after the security middleware, and the image runs `collectstatic` at build time. The ALB and gunicorn need nothing extra.
    - **No hashed names.** Storage is `CompressedStaticFilesStorage` (gzip copies, no manifest), so tests and the local loop need no `collectstatic` step.
    - **Why:** `runserver` serves static files under `DEBUG`, so every local gate passed while staging served none. The first cloud run after this ADR loaded every page with no theme and no JavaScript. `test_static_serving.py` now runs the app with `DEBUG` off, the way gunicorn does.

**Consequences.**
- Every page uses the same vocabulary. A new page uses `{{ ui.* }}` and the tokens, never a palette color (`slate-400`, `emerald-300`…).
- Tests assert on ids, roles and `data-*` hooks, not on class names.
- **Not yet done:**

## ADR-073 — Hooks on case life-cycle events; the Sumo playbook → Watch → IRM pattern
**Status:** Accepted; built 2026-11-28 (as built at the end) · *Resolves #80 (spec-gap). Builds on ADR-023 (signed event webhooks), ADR-059 (correlating by the source's id), ADR-066 (IRM paging), ADR-070 (the assessment SLA).*

**Context.** The first real deployment is Watch + Sumo Logic + Grafana IRM. Sumo monitors run an automation playbook whose first step calls Watch. If Watch is down, Sumo has to page IRM itself (a dead man's switch). Beyond that, Dave wants hooks registrable per case life-cycle event, not just webhooks in for intake and out for paging.

**Decision (Dave, 2026-11-28).**
1. **The playbook call acks now; Watch decides later.**
   - Watch answers Sumo's call in under a second with the case it opened or matched (`CASE-0000-0042`, stage, URL), and the playbook ends there.
   - Assessment, enrichment and promotion happen inside Watch.
   - The playbook's dead man's switch pages IRM only when Watch doesn't answer, or answers with an error. A slow assessment can never look like Watch being down.
   - Once Watch has answered, the assessment SLA (ADR-070) is the backstop: if nobody concludes in time, T2 is paged.
2. **Watch pages IRM directly when it's up.** Paging stays on Watch's `notify` seam: promotion, tier escalation, resolve clears.
   - Sumo pages only as the dead man's switch.
   - Both use one grouping key derived from Sumo's alert id, so if both fire (Watch received the call but the answer was lost), IRM shows one alert group, not two pages.
3. **Hooks react; they never gate.** A hook runs after a life-cycle event and can't block or change the case.
   - The events: case opened, assessed (concluded), promoted, acknowledged, escalated, resolved, sent to review, closed; race mode started or ended; communication sent.
   - Delivery is at least once, with retries and a delivery log.
   - Anything that should change the case comes back in through the API or MCP, as a person would (ADR-068).
4. **First action: the signed webhook.** A hook POSTs the event in ADR-023's HMAC-signed format to a URL. It filters on event type and case fields (source, service, customer, severity, tier, stage). This generalizes `WebhookSubscription` rather than adding a second mechanism.
   - Paging, email and "run a check" stay as they are today, and can become hook actions later if needed.

**As built (2026-11-28).** The open details are settled as follows:
- **The Sumo call:** `POST /api/signals/sumo` takes the intake secret (header or `Authorization: Bearer`) and `{alert_id, name, status: Active|Resolved, description?, severity?, query?, alert_url?, customer?, service?, supplier?}`.
  - It goes through the signal path: an assessment, fanned into the scope's existing one if any (ADR-060).
  - The alert id is the source event id, so a retry opens no second case, and it's the correlation key (`sumo-<alertId>`), so the Resolved notification finds the case (ADR-059).
  - The answer comes before any assessment runs: `{outcome, cases: [{number, stage, …, url, page_group}]}`.
- **The grouping key:** `services.page_group(case, tier)` is `sumo-<alertId>-<tier>` for a case that came from Sumo, else `watch-<env>-<case id>-<tier>`. The playbook's dead-man step pages IRM with alert uid `sumo-<alertId>-T1` and `tier: T1`.
- **The event catalog** (`hooks.EVENTS`): case.opened, concluded, triaged, promoted, acknowledged, escalated, resolved, review, closed, update_sent; mode.race.opened, closed, suggested; check.completed.
  - `case.acknowledged`, `case.concluded`, `case.review` and `case.closed` are new.
  - Every `case.*` event carries a `case` snapshot: number, stage, tier, severity, source, service, customer, supplier, outcome, correlation key.
- **Filters:** `WebhookSubscription.filters`, for example `{"source": ["sumo"], "severity": ["P1","P2"]}`, matched against the snapshot. An event with no case reaches only hooks without filters.
- **Delivery:** failed local deliveries retry with backoff (1, 2, 4, 8 minutes, up to 5 attempts) from the operations sweep; in the cloud the queue's redrive does it. The delivery log shows the attempts.
- **Management, admins only:**
  - the Hooks page (formerly Webhooks): events from the catalog, filters, remove;
  - `GET/POST /api/hooks/`, `DELETE /api/hooks/<id>/`;
  - MCP `list_hooks`, `add_hook`, `remove_hook`;
  - `wt hooks`.

  Everyone can see hooks and deliveries; secrets are never shown. Adding a hook was open to any signed-in user before, which this fixes.
- **Not built:** hook actions other than the signed webhook (paging, email and running a check stay where they are).

---

## ADR-074 — The operations loop runs in the cloud as its own service
**Status:** Accepted 2026-11-29 · *Resolves watch#81 (spec-gap). Amends ADR-051 §1. Builds on ADR-025 (queue), ADR-054/055 (assessment automation), ADR-060 (captures).*

**Context.** Locally, `make operations` runs `operations_tick --loop`. One sweep claims queued assessment automation, diagnostic runs and status-page captures, enforces communication deadlines and auto-send, and runs the ADR-051 cadence (T1 nudges that escalate, the T2 digest). The cloud had no runner for it: the worker service runs `run_sqs_worker`, and ADR-051's "EventBridge Scheduler → SQS" was never built. The first cloud smoke run after ADR-072's static-files fix showed it: a policy-driven assessment stopped at `signal_received`.

**Decision.**
1. **A third ECS service per environment, `watch-<env>-operations`** (platform `modules/app/operations.tf`). Same image and containers as the app; the command is `operations_tick --loop`, exactly as local. Gated by `enable_operations` (default on).
2. **A singleton.** One task, and rolling deploys stop the old task before starting the new one (minimum 0%, maximum 100%), so two sweeps never claim the same row.
3. **The app's task role**, not the worker's: the tick calls what the app calls (Step Functions for a nudge escalation, email, the AI provider, SQS send). The pipeline already holds PassRole for it.
4. **Deployed by the pipeline** beside the worker (`Deploy<Env>Operations`, run order 2, behind the migration hook), from the worker's imagedefinitions file: same container name, same image.
5. **`live-verify` checks it** the way it checks the worker: alive on a real image for at least 60 seconds, since a crash loop reports a healthy count between restarts.
6. **Saved checks in the cloud.** There's no Prometheus in a product environment (Watchtower is platform-only). `seed_demo` seeds "Watch · public status page reachable", an HTTP check of the environment's own status page, when that URL is HTTPS. Fixture rules stay local examples, so the e2e suite uses an HTTP check of `STATUS_URL` in the cloud where it uses a fixture locally.
7. **Staging runs the local flag set** (platform `staging/config`), including the cadences and `update_email_autosend`, so the smoke suite exercises the same paths. Delivery there is the local outbox. Prod keeps the defaults (off) until each flag is chosen.

**Consequences.**
- *Gain:* cloud and local run the same loop, so what passes `make e2e` exercises the same code in staging.
- *Cost:* one more Fargate task per environment (about $9 a month each).
- *Cost:* a singleton has a gap of a minute or so during a deploy; queued work waits and runs on the next sweep, so nothing is lost.
- **Not yet done:** status-page captures need Chromium in the image (ADR-060); the cloud image doesn't carry a browser yet, so captures fail there.


---

## ADR-075 — An eval gate for the triage AI fallback
**Status:** Accepted 2026-12-07 · *Resolves watch#88 (F-068), first half. Builds on ADR-036 (T1 triage, §6 synthetic data), ADR-037 (routing matrix), ADR-034 (provider seam).*

**Context.** The routing matrix is deterministic and unit-tested. The AI fallback, which classifies evidence the matrix can't, is what drifts when its prompt or model changes, and nothing measured it. A wrong `false_positive` auto-resolves a real incident in highway mode (ADR-036 §4), so drift there has a cost.

**Decision.**
1. **A checked-in eval set,** `backend/evals/triage_cases.yaml`: 24 synthetic incidents, each with its error spans and the expected `(responsibility, fault_domain, verdict)`. 12 real (7 ours, 3 the client's, 2 a vendor's), 6 false positives, 6 undetermined. A field that isn't meaningful for a case (an owner for a false positive) is `null` and isn't scored. Every case must stay unmatched by the matrix, or it never reaches the model; a unit test enforces that.
2. **Scored as triage sees it.** Evidence is rendered by triage's own renderer and sent through `triage_ai.classify` with the configured provider (Conduct locally). Each case runs 3 times. A run is a full match when every non-null expected field matches; a reply that breaks the JSON contract counts as a contract break, never a match. Per-field and per-verdict accuracy are reported but don't gate.
3. **The gate,** against `backend/evals/triage_baseline.json`: fail when full-match accuracy falls more than 5 points below the baseline, or when contract breaks exceed the baseline's by more than 2 (breaks are a handful per run: the first two measurements had 2 and 1). A different provider or model has no baseline and fails until one is recorded on purpose (`UPDATE_BASELINE=1`).
4. **Comparison runs:** `make eval-triage MODEL=<model>` asks Conduct for that model by name (`CONDUCT_MODEL`) and reports without gating. A run in which the model never answers (refused, unreachable) stops with the error rather than scoring non-answers as contract breaks. The report includes an expected → answered verdict table, since real → false positive is the error that costs most.
5. **When it runs:** `make eval-triage` (needs Conduct, so not in pre-commit). It runs when the triage prompt, the model or the case set changes, and before a release. The baseline stores the prompt's and the case set's hashes, and a hermetic unit test fails when either changes without a new baseline, so a prompt edit can't be committed unevaluated.

**Consequences.**
- *Gain:* prompt and model changes to triage are measured before they ship, with no AWS account.
- *First baseline (gemma4:e4b via Conduct):* 38.9% full match (a second run: 37.5%, the same 16 misses). Real 69%, false positive 17%, undetermined 0%: the model never answers undetermined and calls most false positives real (the safe direction, since only a false positive auto-resolves). Responsibility 75%, fault domain 94%: our own CDN-origin faults read as a vendor's. That is the first target for prompt work.
- *Claude comparison (2026-12-07, same prompt, through Conduct by model name, `make eval-triage MODEL=…`, two runs each):* Claude Sonnet 5.5 82% / 82% full match, Claude Haiku 5.5 72% / 71%, against gemma4:e4b's 39%. Both answer undetermined correctly every time and broke no replies. The costly error, a real incident called a false positive (it auto-resolves), happened 0 times in 72 real-incident runs for Sonnet and once for Haiku; gemma calls most false positives real instead. Haiku's other real-incident misses go to undetermined, which is harmless but leaves the incident to the SLA clock. Recommendation: Sonnet 5.5 for the triage fallback in production (`BEDROCK_MODEL_ID`), Haiku 5.5 where cost matters more than catching every real one.
- *Cost:* about 8 minutes of Conduct per run; the labels are one person's judgment, so the baseline is a reference point, not ground truth. Cases the model reliably misses are kept: they show what it can't do.
- **Not yet done:** the second half of #88, faithfulness of drafts (RCA, handoffs, updates) against the case's evidence; and the same set through AgentCore on-demand evaluation on a Bedrock deployment.

---

## ADR-076 — The triage assistant earns autonomy from its grades, and loses it faster
**Status:** Accepted and built 2026-12-07 · *Resolves watch#89 (F-068). Refines ADR-037 (the matrix disposes) and ADR-050 (grades; its guardrail asks for this ADR before grades feed routing). Uses ADR-075 (the eval gate's fingerprint).*

**Context.** The matrix decides what the triage assistant may act on: today only `auto_resolve` of a false positive in highway mode, and `auto_escalate` of internal real cells in race mode. Every other cell is `no_action`. ADR-050 grades the assistant's decisions on the same scale as a T1's, but nothing reads those grades back into what it may do. The AgentCore talk behind F-068 called this "earn": sustained scores move an agent toward autonomy, regressions move it back.

**Decision.**
1. **The unit is one disposition:** a verdict × cell × mode entry in `triage-matrix.yaml`. A proposal moves exactly one of them, and only to an action the matrix already has. A new action (parking a vendor cell, notifying a client) needs its own ADR first.
2. **Only the AI's record counts.** Graded `TriageDecision`s whose provider is an AI (not `matrix`), in that cell, with the latest grade of each decision (ADR-050 §2).
3. **The record belongs to a model and a prompt.** Decisions count only under the provider, model and prompt hash that made them, the ADR-075 fingerprint (`TriageDecision` gains the prompt hash). A model switch or a prompt edit starts the count again.
4. **Widening is proposed, never applied.** A disposition is proposed for widening when, in a rolling 30 days: at least 20 graded AI decisions in that cell, at least 95% graded `correct`, no costly miss, and the ADR-075 eval gate passes on the same fingerprint. A person enacts it as a PR to the matrix (ADR-037 §1).
5. **Narrowing applies at once.** On a costly miss (an action the assistant took that was graded `missed`, e.g. an auto-resolve that was real), or when a cell with an action falls below the step-4 bar, that cell is narrowed to `no_action` immediately. **Deviation from the discussed mechanism:** this is not an ADR-003 flag, because flags come from AppConfig and only a deployment changes them. It is an append-only `AutonomyOverride` row (cell, verdict, mode, reason, the grade that triggered it, created_at), which `dispose()` checks before the matrix. A person clears it (T3, with a reason, over API/MCP/wt), and a narrowing proposal asks for the matching matrix PR. It can only hand work to humans, never take it away.
6. **Surfaced where rates already live:** a proposals section on the reports page beside the per-tier rates, computed on demand; `GET /api/triage/autonomy/`, an MCP tool and `wt autonomy` (ADR-068). An automatic narrowing also writes a history entry on the case whose grade triggered it. No new notifications.

**Consequences.**
- *Gain:* the assistant's autonomy follows evidence from both production (graded decisions) and the lab (the eval gate), and the matrix stays the one reviewed policy.
- *Gain:* the ratchet is asymmetric on purpose: earning takes a month of graded work and a person's PR; losing takes one costly miss.
- *Cost:* at today's volume most cells will not reach 20 graded decisions in 30 days, so widening is rare. That is acceptable: nothing widens on thin evidence.
- *Cost:* proposals depend on people grading; an ungraded month proposes nothing.

**As built.** `incidents/autonomy.py` (`status`, `on_grade`, `clear`, `active_override`); `AutonomyOverride` and `TriageDecision.prompt_sha256` (migration 0009); `routing_matrix.entry_key` / `actions_for`; `grading.record_grade` calls `autonomy.on_grade` for triage grades; `triage.run_triage` disposes `no_action` under an active override for AI decisions (matrix decisions are untouched) and says so in the history. Surfaces: `GET /api/triage/autonomy/`, `POST /api/triage/autonomy/overrides/<id>/clear/` (T3), MCP `get_triage_autonomy` / `clear_autonomy_override` (in the ADR-068 contract map), `wt autonomy [clear <id> --reason]`, a "Triage autonomy" section on the reports page, and the `wt guide grading` topic. Details settled while building: an `undetermined` grade counts neither way; a costly miss is a `missed` grade on a decision whose disposition was an action; a slip needs at least 20 graded decisions on the same fingerprint; widening targets are the actions the matrix already uses for that verdict, so `undetermined` never widens. Tests: `test_autonomy.py`.

## ADR-077 — Act on what you saw; the engine is checked by properties and a model
**Status:** Accepted and built 2026-12-20 · *F-084. Refines ADR-001 ("act if still applicable") and ADR-007 (one token per tier; the commit Lambda as single writer). Adds verification beside ADR-075's eval gate.*

**Context.** Every check Watch had tested examples someone wrote. The engine's risk is orderings: people acting on views that went stale, SLA timeouts, Lambdas that run late or twice. F-084 added property-based tests (Hypothesis) and a TLA+ model checked by TLC. On their first runs they found four defects that example tests had missed:
1. A stale Escalate skipped a tier. `services.escalate` checked only the stage, so someone looking at T1 after the SLA had moved the case to T2 escalated it to T3. A redelivered escalate commit did the same.
2. A stale Resolve closed a case another tier now owned locally, where the cloud's stale token would have refused it, so local and cloud disagreed.
3. A late `record_token` moved a case back a tier. `record_tier_token` set `current_tier` to whatever tier it was given, so a T1 record that finished after the T1 timeout had escalated the case put it back at T1 with a dead token.
4. A case whose execution ended unresolved could never be resolved in the cloud. A T3 timeout, or Escalate at T3, ends in `EscalationExhausted`. The token is dead, the commit Lambda never runs again, and `SendTaskSuccess` raised an unhandled `TaskTimedOut` (a 500). The same handling silently dropped any action sent while no token was stored (between a commit and the next `record_token`).

**Decision.**
1. **Act on what you saw.** `services.escalate` and `resolve` take `from_tier` and leave a case that has left it alone. `act()` passes the tier of the view it was given. The ASL's escalate commits pass `fromTier` (their state's tier), and the commit Lambda forwards it. A redelivered commit is a no-op, so an ASL `Retry` on the commit tasks is now safe.
2. **Refused, not dropped.** `send_outcome` returns False when Step Functions refuses the token (`TaskDoesNotExist`, `TaskTimedOut`, `InvalidToken`) or no token is stored. `act()` then answers 409 ("moved on before your resolve landed; reload"). Locally it checks the committed result the same way. An Escalate that finds the case already at the tier it asked for (a double-click, or the SLA got there first) is not an error.
3. **A tier is never re-entered.** `record_tier_token` ignores a record for a tier below the case's.
4. **The API resolves an orphan.** When a resolve's token is refused and `DescribeExecution` says the execution is no longer RUNNING, `act()` calls `services.resolve` itself (with `from_tier`) and writes a history entry saying so. The commit Lambda stays the single writer while an execution runs; an ended execution has no writer, so the API takes over for that one action. If Step Functions can't be asked (no permission, throttled), it refuses rather than guesses. Escalate at T3 still ends the execution and raises the ADR-001 alarm.
5. **Verification lives with the code.** `test_engine_properties.py` (the lifecycle against a reference model, with stale views, timeouts, redelivered commits and late records), `test_intake_properties.py` (ADR-009: volatile fields, key order and source ids; one open case per key across deliveries and resolves) and `test_autonomy_properties.py` (ADR-076 over random grade histories) run in `make test`. `escalation/spec/EscalationEngine.tla` models the cloud engine: the ASL states, both Lambdas, stale views and timeouts. `make verify-engine` runs TLC (in a Java container, jar pinned by sha256) against these properties:
   - **Invariants:** tiers in order, resolved once, no zombie timer, the row follows the engine and is never ahead of it.
   - **Action property:** the tier never goes back.
   - **Liveness:** every incident closes.

   Each defence is a constant in the model. Turning one off makes TLC print the shortest trace it prevents.
6. **Not Lean.** Watch's pure logic is finite tables that tests already check exhaustively. Proofs would duplicate the code for little gain.

**Consequences.**
- *Gain:* the engine's concurrency claims are checked over every interleaving (in the model) and over many random ones (in the code), not argued.
- *Gain:* a person acting on an old page gets a clear 409 instead of a skipped tier or a silent no-op, and an exhausted case can be closed.
- *Cost:* the model and the code can drift. The model is reviewed whenever the ASL or `services`' lifecycle functions change, and a property test that needs a new rule is a hint that the model does too.
- *No IAM change:* the app role already allows `states:DescribeExecution` on the escalation executions (`~/platform` `modules/app/iam.tf`). Not yet exercised in the cloud.

**As built.** `services.escalate/resolve(from_tier=)`, `services._check_landed` / `_resolve_orphan`, `services._rank` (record guard), `escalation.send_outcome` → bool, `escalation.execution_ended`; `fromTier` in the four escalate-commit payloads of `statemachine.asl.json` and in `escalation/lambdas/commit.py`; callers in `cadence`, `triage`. Tests: the three property suites, `test_statemachine_structure.py::test_escalate_commits_name_the_tier_they_commit_from`, and unit tests for the refusal and orphan paths. Model: `escalation/spec/EscalationEngine.{tla,cfg}`, 1,746 distinct states, complete. TLC with each guard off: FromTierGuard → a retried commit puts the row at T3 while the engine enters T2; MonotonicRecord → a late T1 record moves the row back; OrphanResolve → an exhausted case never closes.


---

## ADR-078 — Status feeds: customers subscribe to the updates Watch sends, over a pull API and MCP
**Status:** Accepted (2026-12-21, F-085 flow 1). Refines ADR-049 (a third outbound form), ADR-051/055 (communications) and ADR-038/068 (MCP).

**Context.** Customers want the status updates Watch writes ("a supplier is reporting degraded service; we see a small rise in errors, below our threshold; still watching") delivered into their own tools, including an AI harness that can act on them, not only as email. MCP's Events extension (SEP-3415, accepted 2026-11-11, Final; the extension is still Beta) and Claude Code's events beta (2026-12-15) make that possible: a subscriber's harness can be woken by an event. But the Python MCP SDK doesn't implement the extension yet (its feature table, `mcp` 2.4.0), Watch pins `mcp` 1.28.1, and Watch's real use is planned for March 2027. A beta extension can't be on the critical path.

**Decision.**
1. **A feed carries sent communications, never case state.** A feed entry exists only because a person, or an auto-send list they authorised, sent a communication addressed to that feed. Review windows, the AI-drafted label, the `update_email_autosend` kill switch and the receipt all apply unchanged (ADR-051/055).
2. **Feeds are addressed explicitly.** A communication's recipients may include `feed:<slug>` beside email addresses, and an automation policy's recipient list may too, which is how a feed becomes a default. A draft or edit is refused if a feed doesn't cover the case's customer, so a feed can't be misaddressed. Internal-only updates never reach a customer.
3. **A feed subscriber is its own principal.** `FeedSubscriber` (name, slug, the customers it may see, a rotation seed) is not a Django user and holds no tier. Its key is derived like the others (ADR-029/030): `wf_<id>_<hmac>`. Over MCP, a `wf_` bearer sets only the feed principal, so every case tool refuses it as unauthenticated; the customer scope comes from the record, never from an argument.
4. **The stable path is pull.** `GET /api/feed/?after=<cursor>&limit=` and the MCP tool `list_status_updates(after, limit)` return the subscriber's entries in delivery order with a `next` cursor. Each delivery is a `FeedDelivery` row (subscriber, communication, revision, kind), so the cursor is its id and the table is the replay log and the audit. Works with any client today, on the current SDK.
5. **An entry shows** the case number (so the customer can refer to it), the service, the kind (`initial`, `update`, or `resolved` when the case had left the incident stage at sending), subject, body and sent time. Nothing else: no tier, severity, notes or evidence.
6. **MCP Events is a flagged surface over the same rows.** The Events extension (`io.modelcontextprotocol/events`) serves one event type, `status.update`, by poll (`events/poll`) and push (`events/stream`), behind the `mcp_events` flag (default off, read when the MCP process starts, on in local dev). Webhook delivery is not offered until it has callback verification and SSRF guards. Only a feed subscriber may subscribe; arguments narrow by `service`; a cursor is the delivery id and `null` starts from now; each occurrence's `eventId` is stable (`feed-delivery-<id>`) so clients can deduplicate. A push stream heartbeats (30 s by default, clamped to 5–60 s) and ends itself after 15 minutes, and the client reconnects with its cursor, so no worker is pinned for ever (ADR-024's pattern). The Python SDK doesn't implement the extension yet, so Watch provides it through the SDK's extension API (`MCPServer(extensions=…)`); when the SDK ships one, prefer it. The pull path stays the contract. The pull path stays the contract; Events only changes how a subscriber learns there's something to pull.

**Consequences.**
- A customer's harness can follow our updates with a single key and no public endpoint of its own; when Events lands, it can be woken instead of polling.
- What a customer sees is exactly what we chose to send them. The cost is that a feed is only as current as our communications cadence.
- A new principal type means a new credential to manage. It's derived and rotatable, and holds no case powers by construction.
- Customer names are configuration, never in the repository; tests use invented ones.

**As built.** `incidents/feed.py` (recipient parsing, scope check, delivery, entries), `FeedSubscriber` / `FeedDelivery` (migration 0010), `apikeys.feed_key_for` / `subscriber_for_feed_key`, `communications` (`feed:` recipients, delivery records), `GET /api/feed/` (`feed_api.py`), MCP `list_status_updates` and the `wf_` branch in the MCP auth middleware (it sets exactly one principal per request), `manage.py feed_key <slug> --write <file>` (mode 600, never printed), admin for subscribers, `wt feed --key-file`, the `wt guide communications` section. Each caller lists only what it can use (`PrincipalToolList` middleware): a feed subscriber sees `list_status_updates` and no prompts, a user sees everything else. The MCP tool wrapper also refuses every tool but `FEED_TOOLS` to a caller with no user, before the body runs; a test calls every registered tool as a feed subscriber. That test also found four tools (`run_check`, `attach_evidence`, `retry`, `engage_specialist`) that validated or looked up input before authenticating; they now authenticate first. `incidents/mcp_events.py` (the Events extension, `mcp_events` flag). Tests: `test_feed.py`, `test_mcp_events.py` (in-process 2.x client: discovery, list, poll paging and filters, refusals, a push stream with heartbeats), `cli/tests/test_cli.py`. Verified live on `make dev`: a misaddressed feed refused, a sent update read with `wt feed` and over MCP, a case tool refused to the feed key.

---

## ADR-079 — Two-way status feeds: the customer verifies impact and recovery, and talks to us
**Status:** Accepted (2026-12-21, F-085); built (see As built). Refines ADR-078 (feeds), ADR-051/055 (communications), ADR-059/060 (signals and recovery).

**Context.** ADR-078 tells a customer what we sent. The customer's own systems know things we can't: whether their users actually feel a supplier's degradation, and whether they are really back to normal. Dave's scenario (2026-12-21): Watch notices a supplier degrade, maps it to the customer who depends on it (ServiceDependency), and pushes "we think you're affected, please verify". The customer's agent wakes up on the event, checks its own systems and answers. Through the incident we update every so often and they can ask or tell us things at any time. When we see recovery we ask them to verify it, and their agent confirms or says what remains. Two systems compare perceived impact, and closure gets verified from both sides.

**Decision.**
1. **Watch asks with a request on the update.** A sent communication to a feed may carry `request: {verify: "impact" | "recovery", request_id}`. It is an optional field on `status.update` (additive, as SEP-3415's schema-evolution rules allow), so subscribers follow one event type.
2. **The feed principal gets a narrow way to write back.** It gets a few tools beside `list_status_updates` (shape to settle when built: report impact, answer a verification request, send a message), with REST equivalents. It may only write to cases that were sent to its feed. What it writes lands in the case history as customer-reported evidence, attributed to the subscriber, and the customer's answers are tied to the request they answer.
3. **Watch's answers go through the communications pipeline.** A customer's question or message wakes Watch's side (an internal event for responders, flow 3), and the assistant drafts a reply as a communication to the feed with the usual review window: a person edits, sends or cancels it, and only auto-send lists send by themselves (ADR-051). No AI answers a customer's AI unattended, so the two can't loop and every message is audited.
4. **Double verification is recorded, not blocking.** Watch resolves as today. The case records the customer's recovery answer: confirmed, still affected (with what remains), or no answer by a deadline. "Still affected" after we resolved comes back as a related signal (ADR-060), not a silent reopen (ADR-059). Reports show closures the customer didn't verify.
5. **Both directions are untrusted text.** Customer messages are stored and shown as data, never followed as instructions by Watch's AI; they are bounded in length and rate. What we send is reviewed or comes from an authorised auto-send list.
6. **Tested with two prompts.** The repository keeps a subscriber session prompt (an invented customer's T1) and a Watch responder prompt, plus a scenario runbook through detect, verify impact, conversation, recovery and double verification.
7. **A customer's "affected" opens the incident** (Dave, 2026-12-21, after the two-session run). When a feed answers an impact check `affected` on a case still being assessed, the case is promoted, with the customer's confirmation as the immediate-incident reason. It starts at **P4** unless a person or a policy has already classified it; if the customer insists the impact is bigger, a responder digs in and raises it. `not_affected` opens nothing.

**Consequences.**
- Impact is measured from both sides, and "back to normal" means both systems agree, with a record when they don't.
- The feed principal stops being read-only, so its write tools need the same scoping and abuse limits as a public endpoint (ADR-027's posture).
- A customer's silence never blocks us; the cost is that some closures stay unverified, which reports make visible.
- Real names stay out of the repository; the prompts use invented ones.

**As built (2026-12-21).**
- *Requests:* `CommunicationRevision.verify` (impact | recovery), set from the draft form, API, `wt do … email verify=…` and MCP `draft_communication(verify=…)`; needs a feed recipient; an edit keeps it unless it changes it. Feed entries and `status.update` carry `request: {verify, request_id}` (the communication id).
- *Writing back:* `FeedReply`; `feed.answer` / `feed.message`; MCP `answer_request` / `send_message` (the feed key now lists these with `list_status_updates`); `POST /api/feed/answers/` and `/api/feed/messages/` (DRF views with no authentication classes, so session CSRF doesn't apply); `wt feed … answer|message`. Scoped to the subscriber's cases, 4,000 characters, 60 replies an hour; history kinds `customer_answer` / `customer_message`, actor `feed:<slug>`; outbound `case.customer_reported`. `get_case` shows `customer_verification`. "Still affected" on a resolved case opens a linked assessment (source `customer`).
- *Watch's side:* the Events extension now has two event types, visible by caller: `status.update` for feed keys, `customer.reply` for responders holding a tier (filters `case`, `feed`). Behind `feed_reply_drafts` (default off, on locally) the operations sweep drafts a reply to each customer message from the last day, to that feed only and never auto-sent, through the nudge provider seam (`feed_reply` GenAI span) with the customer's text quoted as data and a holding-reply stub fallback.
- Verified live: an impact request answered by a subscriber's Claude Code 7 seconds after it was sent.
- *From the two-session run (2026-12-21):* §7's incident opening (`feed._open_incident`, P4 via an `impact_classified` entry from the feed, promotion with a customer-confirmed policy reason); feed entries carry `request.answered`, the feed's latest answer, so a fresh subscriber session sees what it already said (all three interfaces, and `wt feed` prints it); reply drafts now see the case's recent evidence, notes and actions, and the prompt says to admit when the facts don't answer the question.
- *Testing:* `docs/feeds/` holds the subscriber prompt (an invented customer's T1), the responder prompt (Watch's T1) and the two-session scenario runbook; `make feed-key` adds the demo feed and writes its key (`feed_key --create`).

---

## ADR-080 — API, MCP and CLI parity, enforced; the engine is verified through all three
**Status:** Accepted (2026-12-21, F-085). Refines ADR-056 (API → wt → MCP), ADR-068 (the whole life cycle over MCP) and ADR-077 (act on what you saw; properties and a model).

**Context.** In real use the REST API, MCP and the `wt` CLI act on the same cases at once, from different clients: a person in the UI's API, an assistant over MCP, a script with `wt`, a customer's harness on its feed. Existing checks covered pieces (ADR-068's lifecycle map, `wt`'s action reference), and the gaps showed. The day this was decided: a field added to MCP's `get_case` but not the API's case detail; MCP unable to read a communication's body; and MCP's `acknowledge` / `escalate` / `resolve` without `expected_tier`, so an assistant retrying from a stale view escalated twice (T1 → T2 → T3), the bug class ADR-077 had closed in the engine. Dave (2026-12-21): the surfaces must be exhaustively tested for parity, and the property tests and the TLA+ model shouldn't pass unless the CLI, API and MCP all do.

**Decision.**
1. **One registry of capabilities** (`incidents/surfaces.py`): each row names its API route, MCP tool and `wt` command. A surface that doesn't offer one has either an exemption with a reason (machine-to-machine intake, vendor adapters, probes, the public status page, client-side `wt` helpers) or a listed gap.
2. **A parity test holds it to the code** (`test_surface_parity.py`): every MCP tool, API route and `wt` command is registered and every registered one exists; every row covers its three surfaces; `GAPS` is a ratchet, failing on a new gap and on a closed one still listed. Read shapes match: case detail (MCP and `wt show --json` carry every field of the API's, as the API renders it), a communication (API, `get_communication`, `wt comm --json` identical), a feed and a feed reply (API, MCP, `wt feed`).
3. **The property tests act through all three.** Each person's step in the engine's state machine goes through a randomly chosen interface: the API's HTTP views, the MCP tools, or `wt`'s real `main()` with its transport routed to Django's test client (`tests/surfaces_harness.py`). A step's acceptance must match the model whichever interface it came through. Mutation checks: MCP ignoring `expected_tier`, or `wt` dropping `--expect`, each fails with a shrunk trace naming the interface.
4. **The TLA+ model has the interfaces too.** People act through `{api, mcp, cli}`; `ApiSeesTier` / `McpSeesTier` / `CliSeesTier` say whether each carries the tier seen, and the new invariant `ActedOnWhatWasSeen` holds only when all three do (with MCP acting on "now", TLC finds the double escalation in 8 steps). `test_engine_conformance.py` checks those constants against the real API serializer, MCP tool signatures and `wt` parser, and `make verify-engine` runs it before TLC, so the model can't pass on a surface the code doesn't match.
5. **A new capability or read field lands on all three in the same change**, or the registry says why not.

**Consequences.**
- Drift between the interfaces now fails a test the day it's introduced, not in a live run.
- The registry is one more file to keep current; the parity test makes forgetting it a failure, not a silent omission.
- The property tests are slower (each step may go through HTTP or the CLI); still under a minute.
- Known gaps at adoption (case links on the API and `wt`; the outbox, timer changes, reports, `whoami` and heartbeats on MCP; the session check on the API and `wt`; the environment status reads on MCP and `wt`) were closed the same day; `GAPS` is empty. Each pair calls one shared function, and a shape test proves the interfaces return the same thing.

**As built.** MCP `acknowledge` / `escalate` / `resolve(expected_tier=…)`; MCP `get_communication`; MCP `get_case` starts from the API's `CaseSerializer`; one `feed.reply_json` for every interface; the case API's `customer_verification` (detail only) and `wt show` printing it; `incidents/surfaces.py`, `tests/surfaces_harness.py`, `test_surface_parity.py`, `test_engine_conformance.py`; `EscalationEngine.tla` (`Surfaces`, `Act(v, a, s)`, `ActedOnWhatWasSeen`) and its cfg; `make verify-engine` runs the conformance test first. TLC: 1,746 distinct states, depth 21, no error.
Gaps closed: `GET/POST /api/cases/<n>/links/` and `wt link`; `POST /api/checks/session/` and `wt check` (`checks.manual_json`); MCP `whoami`, `list_outbox`, `get_report`, `set_timer`, `list_heartbeats`, `get_environment_status`, `list_environment_digests`; `wt env status|digests`. Shared: `services.links_json`, `api_common.me_json`, `operations_api.outbox_json` / `report_json` / `set_timer`, `assessment_api.heartbeats_json`, `views.env_status_json` / `env_digests_json`. The shape tests also caught a `wt` bug before it shipped: `check --user` overwrote the global `--as` user.

---

## ADR-081 — Drafts are reviewed in the harness; Watch keeps the clock
**Status:** Accepted (2026-12-21, F-085 flow 4). Refines ADR-051 (the drafted update with a countdown), ADR-055 (review windows) and ADR-079.

**Context.** A responder working in Claude Code should see the assistant's drafts (cadence updates, replies to customers' feed messages) without watching the UI, and act on them in the window. Dave (2026-12-21): the draft and its countdown show up in the harness, and if nobody acts the message goes out; we agreed the clock and the send stay in Watch, because a harness may be closed, capped (Claude Code stops after 20 unattended responses) or asleep, and an unattended send through a harness would bypass its permission prompts.

**Decision.**
1. **Pending reviews on every interface:** `GET /api/communications/pending/`, MCP `list_pending_reviews`, `wt reviews`. Every draft in its review window across open cases, soonest deadline first, with who drafted it (`ai_drafted` for the assistant's). One shared function (`operations_api.pending_reviews_json`); a parity test proves the three match.
2. **A `communication.review` event** (MCP Events, behind `mcp_events`) for responders holding a tier: each draft as its review window starts, with recipients, any verification request, `auto_send` and `review_deadline`. The cursor is the window's history entry.
3. **Watch keeps the clock and the send** (ADR-051 §3, unchanged): when a window closes untouched, the worker sends only an authorised auto-send revision; otherwise it lapses (and an AI draft counts as an unanswered nudge). The harness shows the deadline and acts through the same edit, send and suppress tools; it never owns a timer.

**Consequences.**
- A responder's assistant can bring each draft to them with time to act, and the outcome doesn't depend on the harness being there.
- Sending from a person's own mailbox through their harness stays out: replies would land in one person's inbox, and the audit trail would rest on the harness's report.

---

## ADR-082 — Watch follows suppliers' MCP Events as signals
**Status:** Accepted (2026-12-21, F-085 flow 2). Refines ADR-049 (one contract in), ADR-057 and ADR-060 (no monitoring; status pages as evidence), ADR-059 (recoveries) and ADR-065 (adapters).

**Context.** Dave's scenario starts with Watch noticing a supplier degrade. Suppliers that publish MCP Events (SEP-3415) can tell us directly, in a shape that describes itself and carries a stable event id. ADR-049 forbids per-vendor parsers; ADR-057/060 say Watch doesn't poll status pages. A supplier's event feed is neither: it's one protocol for every supplier, and following it is receiving signals the supplier chose to send, not checking whether it's up.

**Decision.**
1. **One generic adapter.** `SupplierFeed` (admin-configured): supplier name, MCP URL (https; plain http only to localhost in development), event type and arguments, and the *name* of the environment variable holding the bearer token (the secret is never stored). Optional payload fields for the title, the condition's id (ADR-059 correlation) and its state.
2. **Polled from the operations sweep** (`supplier_events.run`), at the interval the supplier recommends (`nextPollMs`, floor 5 s), draining up to five pages when it says `hasMore`. The first poll starts from now (no backfill). The network call runs outside any database transaction; each event is recorded in its own.
3. **Each event is a supplier signal** through `automation.receive_signal`, the path a supplier's webhook or email takes: `ServiceDependency` fans it out, a scope already being assessed gets it as evidence (ADR-060), a recovery (`resolved`, `recovered`, `ok`, `operational`) attaches to its condition and never resolves anything (ADR-059). The dedupe key is `<feed>:<eventId>`, so a redelivery is a duplicate; the cursor is saved after recording (at least once).
4. **Failures are recorded, not raised:** the feed keeps the last error and backs off five minutes; a supplier's `truncated` gap is noted on the feed.
5. **Beta, flagged:** behind `supplier_events` (default off, on in local dev). Suppliers' webhooks and email keep working as before; nothing depends on this.
6. **The payload is untrusted text** from outside: it becomes the signal's data and is never followed as instructions.

**Consequences.**
- Any supplier that speaks the protocol (including one running Watch, whose status feeds are MCP Events) can be followed with configuration, not code.
- Configuration and status are admin-only for now (no API, MCP or `wt` surface), so ADR-080's registry has nothing to add; give it all three surfaces if operators need to manage feeds outside the admin.
- Verified live: Watch followed its own status feed as a "supplier" over HTTP; an update posted at 16:46:19 became a signal on Acme's open checkout case at 16:46:39.

---

## ADR-083 — Webhook delivery for status feeds, hardened against the URL being anyone's
**Status:** Accepted (2026-12-21, F-085). Refines ADR-078 (feeds; MCP Events as a flagged surface) and ADR-023/073 (Watch's own signed webhooks).

**Context.** Some subscribers can't hold a stream open or poll: a serverless receiver, a gateway in front of many tenants. SEP-3415 defines webhook delivery for them. Unlike Watch's own outbound hooks (admin-configured, so trusted URLs), here the URL comes from outside Watch, so every way a URL can be abused applies: pointing Watch at internal addresses (SSRF, including DNS rebinding between check and connection), flooding a victim with deliveries, and using Watch's error messages as a probe.

**Decision.** `incidents/feed_webhooks.py`, behind `mcp_events` (Beta), for feed subscribers' `status.update`:
1. **`events/subscribe` / `events/unsubscribe`** on the Events extension. The subscription key is (subscriber, url, name, arguments); its id is derived from the key (`sub_<sha256>`) and travels in `X-MCP-Subscription-Id`. Subscribe is idempotent: a refresh renews the TTL (granted between 5 minutes and 24 hours; no never-expires grant), reactivates a suspended subscription, and replaces the secret. A new subscription starts from now, or replays from a cursor the client supplies.
2. **The client's `whsec_` secret** (base64 of 24 to 64 bytes; Watch never makes one) signs every POST: Standard Webhooks `webhook-id` (high-entropy, reused across retries), `webhook-timestamp`, `webhook-signature: v1,<HMAC-SHA256>`. After a rotation, the previous secret also signs for an hour.
3. **No delivery before the receiver consents:** a signed `verification` envelope whose challenge it must echo in a 2xx body, compared in constant time; cached per (subscriber, url); at most five challenges per host per ten minutes.
4. **SSRF-hardened transport for every POST and challenge:** https only, no credentials in the URL; the host is resolved at delivery time and every address must be globally routable; Watch connects to the checked address with the hostname in `Host` and TLS SNI (certificate checked against it), never follows redirects, and times out at 5 seconds. Private addresses and plain http only with `FEED_WEBHOOK_ALLOW_PRIVATE` in a DEBUG build.
5. **Errors are categories** (`connection_refused`, `timeout`, `tls_error`, `http_4xx`, `http_5xx`, `challenge_failed`), returned as `CallbackEndpointError` (-32027) on subscribe and in `deliveryStatus`; never the endpoint's response.
6. **Delivery at least once** from the operations sweep: each sent update is queued per matching subscription; up to five attempts with backoff (1, 2, 4, 8 minutes) within fifteen minutes; `410` and `413` are final; ten consecutive failures suspend the subscription until a refresh. Each body carries a watermark `cursor`: every event at or before it was delivered or given up on. Expired subscriptions are dropped.

**Consequences.**
- A subscriber gets pushed updates without an open connection, and Watch can't be turned against internal services or third parties through it.
- The secret is stored to sign with (as Watch's own hook secrets are); a leaked database leaks webhook secrets, which the subscriber rotates by resubscribing.
- Only `status.update`, only for feed keys; responders' event types stay poll and push.
- Verified live: a local receiver that checks signatures passed the challenge, was subscribed over MCP, and received a signed update 4 seconds after it was sent.

---

## ADR-084 — Cards in the chat harness: MCP Apps, one card for the read tools
**Status:** Accepted (2026-12-22, F-087). Refines ADR-038 (the MCP server) and ADR-068 (the full life cycle over MCP).

**Context.** Most people will operate Watch from a chat harness (F-086: Claude today, Sumo's Mobot and Dojo agents as the north star), so the experience there should be visual, not only text. MCP Apps (SEP-1865, Final; extension `io.modelcontextprotocol/ui`, spec 2026-01-26, Stable) lets a tool name a `ui://` HTML resource that the host draws in a sandboxed iframe and hands the tool's result to. We checked for an accepted spec before writing anything ourselves: the Python SDK Watch uses (mcp 2.4) ships it as `mcp.server.apps`. Claude on the web, desktop and iOS draws these cards; Claude Code's terminal shows the tool's text result; Mobot's support is unknown.

**Decision.** `incidents/mcp_apps.py` and `incidents/mcp_cards/`:
1. **The SDK's `Apps` extension** serves the card as `ui://watch/card.html` (`text/html;profile=mcp-app`, `prefersBorder`). Tools stay registered through `mcp_server._tool` (auth, error mapping); a tool with a card gets `_meta.ui.resourceUri` and structured output, so its data travels as `structuredContent` next to the same text as before (a list's text is still one block per row).
2. **One card, seven views**, chosen by the result's shape (as Bosshardt's portal does, F-044), so a tap can move between them with Back:
   - `get_case`: stage, tier and acknowledgement badges; the tier's SLA clock, ticking; the escalation ladder (T1 → T2 → T3 with times); facts; drafts in review with their countdown; customers' verification answers; recent history.
   - `list_cases`: rows that open the case.
   - `list_pending_reviews`: the review queue, soonest first, with live countdowns and AI drafts marked; a row opens the draft.
   - `get_communication`: a draft in full (recipients, verification request, version and who wrote it, the body, the countdown), with Send it now, Edit it and Don't send as asks, and Open the case.
   - `list_status_updates`, on the customer's side: their feed, newest first (the newest eight plus every request still waiting), with unanswered verification requests outlined and Check and answer / Ask Watch as asks; answered ones say what the customer said.
   - `get_escalation_record` (ADR-050), opened from a resolved case too: each tier exit with who made it, the timing verdict, time in tier against the limit as a meter (past the limit shows as such) and the reason; triage decisions; grades already given, or Grade this escalation / Grade this triage as asks that propose a grade and record it only when the person agrees.
   - `get_report`: headline tiles (incidents, assessments, conversion, time to acknowledge and resolve, closed automatically, updates on time), incidents per day as one series of columns over the whole window (each with a tooltip, the peak labelled), and the top sources, services and customers (the rest folded into Other).
3. **A card is presentation only.** No new capability or read field, so ADR-080's registry is unchanged; the tool's result is what the API and `wt` already return. A host without Apps loses nothing.
4. **Taps only look.** The card calls only tools in `mcp_apps.READ_ONLY` (the seven above, to open, go back and refresh), each of which serves only read capabilities in the surface registry. Acknowledge, Escalate, Resolve, sending or holding a draft, answering a verification request and the other next steps are sent to the chat as the person's message (`ui/message`): a case action carries the tier they saw (`expected tier T2`) and a draft action the version they saw, so the assistant confirms and acts through the normal tools with `expected_tier` / `expected_version` (ADR-077). "Open in Watch" asks the host to open the case's link (`ui/open-link`).
5. **Nothing leaves the sandbox.** Each card is one self-contained HTML file: no external scripts, styles, fonts or connections, so the spec's default CSP applies and no `csp` metadata is declared. Case text (titles, notes, customer messages) is set with `textContent`, never parsed as HTML. Colours are Instrument's semantic tokens (ADR-072) with the host's theme variables for surfaces and text, light and dark; the chart colour is one hue per theme, checked with a palette validator for lightness and contrast against each surface (#0b65a8 light, #2f9bd8 dark). (The `/ui/` rule of Tailwind classes only doesn't apply: a card is a separate document with no access to `watch.css`.)
6. **Flag `mcp_apps`, default on**, read when the MCP process starts (as `mcp_events`). Unlike Events it isn't a Beta: the extension is Stable and purely additive.
7. **MCP's draft tools take `expected_version`** (`edit_communication`, `send_communication`, `suppress_communication`), as the API and `wt` already did: a draft changed since the person read it is refused ("This draft changed. Refresh before acting on it.") instead of sent. Before this, MCP always acted on the newest version, so a card's "Send it now" could have sent text nobody on the call had seen.

**Consequences.**
- A new view is a function in `card.html` plus one entry in `CARD_FOR`; the tool doesn't change. Every tool with a card is one the card may call, so it must only read (the test checks the registry).
- `test_mcp_apps.py` holds the rules (taps only look, no external URLs, no HTML sinks, structured content present); `e2e/mcp-card.spec.ts` drives the real card in a stand-in host with no server: every view, the taps between them and Back, refreshes, asks, open-link, the dark theme and an error result.
- The cards are only seen in a host that draws them: Claude on the web, desktop or iPhone through a connector. Claude Code remains the harness for testing behaviour.

## ADR-085 — The answer, and three measures side by side: time to answer, answer quality, time to act
**Status:** Accepted and built 2026-12-29 · *F-090. Refines ADR-036 (the triage taxonomy becomes the case's answer), ADR-050 (grading gains a subject) and ADR-054 (what the assessment stage is for). Written up for adopters in `docs/adding-watch.md`.*

**Context.** Watch's reports measured acknowledgement and resolution, but the question responders are asked first is "is anything wrong, and for whom?", and today the honest reply is often "checking". Timing that alone would teach people to answer fast and wrong, so speed needs a quality measure beside it. Dave, 2026-12-29: the answer is three parts, and speed and quality are optimised together, not as one score.

**Decision.**
1. **An answer is three parts on the case:** `responsibility` (internal = ours, vendor = a supplier's, client = a customer's own app or integration), `impact` (low, moderate or high) and `fault_domain` (software or environment). Impact `none` is a complete answer on its own: nothing is wrong, so there is nobody to route it to. The case gains `responsibility`, `fault_domain`, `answered_at` and `answered_by`; `impact` already existed.
2. **What impact means is configured,** not coded: `settings.IMPACT_SCALE` (env `IMPACT_LOW`, `IMPACT_MODERATE`, `IMPACT_HIGH`; defaults under 5%, 5–20% and over 20% of users). It is shown where impact is chosen and in the report.
3. **Who sets it.** A person or assistant with the new workspace action `answer` (API `case-actions:answer`, MCP `answer_case`, `wt do answer`); a blank part is left as it is. Triage (ADR-036) fills parts nobody has set: a real verdict gives responsibility and fault domain, a false positive gives impact none, undetermined gives nothing. Impact set through `context` or by an assessment policy counts too. `triage_*` stay as triage's own record.
4. **`answered_at` is the first moment the answer was complete, and never moves.** A later change is history, not a new answer. The first answer is the one graded, so a fast wrong answer shows as a quality miss rather than as speed. An `answered` history entry keeps the parts as they were.
5. **Three measures, never blended:**
   - *Time to answer:* case opened → `answered_at`.
   - *Answer quality:* each part of the first answer graded correct, missed or undetermined in the review (ADR-050, subject `answer`, the part as the subject id), once the case is closed or in review. An answer held up when nothing graded was missed.
   - *Time to act:* `answered_at` → the first action that put the case in front of people: a page that went out, a sent communication, or a specialist engaged (`answers.ACT_KINDS`). An action before the answer counts as zero; an impact-none answer needs none. F-091's routing actions add their kinds.
   Reports give each as a median and 90th percentile with its sample, per-part accuracy, how many triage answered, and the impact scale (`answers` in `get_report`, `/api/reports/`, `wt report`, and a section on the reports page).

**Consequences.**
- *Gain:* the measure Watch exists to move is measured, and gaming it is visible.
- *Gain:* the three parts are F-091's routing key; routing by the answer needs no new classification.
- *Cost:* quality is a lagging measure that depends on people grading; ungraded answers show as ungraded, never as right.
- *Cost:* time to act counts only the actions Watch records; work done outside Watch doesn't count until F-091 brings it in.

**As built.** `incidents/answers.py` (`record`, `from_triage`, `note_if_answered`, `measures`), `AnswerForm` and the workspace's Answer panel, `answer_case`, the `answer` grading subject and `EscalationGrade.part`, `reporting._answers`, migration `0015_answer`. Tests: `test_answers.py`.

## ADR-086 — Route by the answer: every action a draft with a timer; a local Jira stand-in
**Status:** Accepted and built 2026-12-30 · *F-091. Builds on ADR-085 (the answer is the routing key). Adds the actions ADR-036 §4 deferred and ADR-076 §1 said need their own ADR. Uses ADR-051's review countdown and the timer catalog (ADR-070).*

**Context.** Once the answer is known, what to do with it is mostly mechanical, and today it's done by hand: an email to the supplier, a ticket for engineering, a page, a note to the client. Dave, 2026-12-29: route by the answer, and as a general principle, "for anything that we can, we should make things as drafts that can have a human review if they're actively engaged, but with configurable timers for these routes so that we're not reliant on the human."

**Decision.**
1. **The routing table** (`routes.wanted`, pure):

   | Answer | Action |
   |---|---|
   | a supplier's, at or above the supplier's threshold (default moderate) | tell the supplier |
   | ours, any impact | open a bug |
   | ours, moderate or high, still being assessed | page the on-call engineer (promote; T1 is paged) |
   | the client's, at or above that client's threshold (default low) | tell the client |
   | impact none, or no answer | nothing |

2. **Every action is a draft with a timer.** A `RouteAction` is drafted when the answer completes or changes. A person can send it now, cancel it, or edit its summary and body (versioned, so a stale decision is refused) through the workspace action `route` (API `case-actions:route`, MCP `decide_route`, `wt do route`) or the case page's Routes panel. When nobody does, the operations sweep does it when its timer runs out. Each kind has its own timer in the catalog (`route_notify_supplier`, `route_notify_client`, `route_open_bug`, `route_page_oncall`; minutes by default, shorter in race mode), changed like any timer. This is now the rule for automatic actions generally: a draft, a reviewer if one is engaged, and a timer so nothing waits on them.
3. **Messages go through communications.** A message route becomes a communication draft with the route's timer as its review window and auto-send on, so it is reviewed like every other message and keeps that machinery (recipients, feeds, the auto-send kill switch). Who to tell is a `RouteContact` per supplier or client: emails, status-feed slugs and the impact threshold (admin). No contact means the route is skipped with a reason on the case, so a person knows to tell them.
4. **A changed answer re-plans.** Drafts the new answer doesn't want are cancelled; what it now wants is drafted. Done, skipped and failed actions stay as history.
5. **Bugs go to a tracker behind a seam:** Jira's REST API v2, creating an issue with the case number and `watch` as labels and the impact as priority. Locally, `local/jira-standin/standin.py` (`make jira-standin`, :8014) speaks the same subset (create, read, update, delete, comment, a small search), so the route runs end to end with no Jira account. Without `JIRA_URL` a bug route fails with that reason rather than silently. Credentials (`JIRA_USER`, `JIRA_TOKEN`) are set by the person deploying, never by an assistant.
6. **Opening a bug is an act** for ADR-085's time to act (`bug_opened`). Messages count when they are sent, pages when T1 is paged.
7. **Behind `answer_routing`,** default off, on in `local/flags`; both branches tested.

**Consequences.**
- *Gain:* the routine "tell the right people" work happens within minutes of an answer, with a person able to steer it and nobody required to.
- *Gain:* time to act now measures something Watch does itself.
- *Cost:* a wrong answer routes wrongly until someone notices; the draft window and the answer's quality grading (ADR-085) are the guards.
- *Not built:* phone calls for clients who pay for them (a contact preference that would page through IRM), and updating or closing the bug when the case resolves.

**As built.** `incidents/routes.py`, `incidents/tracker.py`, `RouteContact` and `RouteAction` (migration `0016_routes`), the four `route_*` timers, `RouteForm` and the Routes panel, `decide_route`, routes in the case detail (detail only), the sweep step in `cadence.tick`, `make jira-standin` and `make serve`. Tests: `test_routes.py` (the table, drafting, re-planning, communications, the tracker through the stand-in, paging by promotion, decisions, the sweep, the surfaces, the stand-in's CRUD).

## ADR-087 — Autonomy classes: what Watch may do alone, what it drafts, what only a person does
**Status:** Accepted 2026-12-30 · *F-092. Generalizes ADR-086 §2 (drafts with timers). Sits beside ADR-076 (triage earns autonomy from grades), which governs how a decision is made; this governs what kind of action may follow without a person.*

**Context.** Watch acts on its own more and more: it triages, drafts messages, routes the answer and now changes telemetry flags. Dave, 2026-12-30: turning on verbose telemetry for a case is "a reasonable thing for an AI to do autonomously," while killing and restarting an ECS task is "something we wouldn't be ready yet to hand over to an AI unsupervised." Watch needs one rule for where each action falls.

**Decision.** Every action Watch can take belongs to one class, chosen when the action is built and recorded in its ADR:
1. **Observational and reversible: act and record.** The action changes what Watch can see, not what customers experience. It is bounded (it ends on its own, at the latest by a time limit) and Watch can undo it. Watch does it immediately, writes it to the case history, and undoes it when it ends. Example: lifting telemetry quiet mode (ADR-088).
2. **Reaches people or systems outside the team: a draft with a timer.** A person who is engaged can edit, send or cancel it; a timer from the catalog sends it if nobody does, so nothing waits on a human (ADR-086). Examples: messages to suppliers and clients, bugs, pages.
3. **Changes production state: a person only.** Restarts, rollbacks, scaling, configuration that changes behaviour for users. Watch may suggest it, gather evidence for it and record it, but never does it. Moving an action out of this class needs its own ADR and a graded record behind it (as ADR-076 does for triage).

When in doubt an action goes in the stricter class.

**Consequences.**
- *Gain:* one test for every new automatic action, and a clear answer for adopters asking what the AI may do alone.
- *Gain:* class 1 shows the value of autonomy at no risk to users, which builds trust for later steps.
- *Cost:* some useful actions (a restart of a stuck worker) stay manual until a later ADR moves them.

## ADR-088 — Telemetry quiet mode, lifted while a case is open (AppConfig and LaunchDarkly)
**Status:** Accepted and built 2026-12-30 · *F-092. The first class-1 action under ADR-087. Uses the flag seam (ADR-003), the timer catalog (ADR-070) and the operations sweep.*

**Context.** To control cost, services emit little telemetry by default: no debug logs, fewer traces for third-party beacons. Telemetry changes need feature flags like any other change, which gives a natural pattern (Dave, 2026-12-30): a master flag `telemetry-quiet-mode`, and one per service, `telemetry-quiet-mode-<service>`. That makes quiet mode a switch Watch can flip while it investigates, so a case gets detailed evidence and the cost lasts only as long as the case.

**Decision.**
1. **The flag holds a level.** A per-service quiet-mode flag's value is the lowest log level the service emits (`debug`, `info`, `warn`, `error`, `fatal`). Each service's `QuietFlag` (admin) names its provider, the flag key, the LaunchDarkly environment if any, and the lifted value (default `debug`). Watch changes per-service flags only, never the master.
2. **Lifts happen at once and are recorded** (ADR-087 class 1; Dave, 2026-12-30). A `TelemetryLift` holds the case, the flag, the earlier value and why it was lifted. The history gets `telemetry_lifted`, and `telemetry_restored` or `telemetry_lift_failed` / `telemetry_restore_failed`.
3. **A case's services** are its own `service`, its policy's service, any service its history names (`service` or `services` in an event's data), and any a person adds (Dave, 2026-12-30). The operations sweep lifts each mapped one once per case.
4. **A lift lasts while the case is open, up to a limit.** The sweep restores the earlier value when the case leaves assessing and incident, or when the `telemetry_lift_max` timer (2 h; 1 h in race mode) runs out, whichever comes first. A lift ended by its limit isn't lifted again for that case automatically; a person can lift it again. (The brief's renewing lease added nothing over this, since only the sweep restores either way.)
5. **Shared and hand-changed flags.** Several cases can lift the same flag; only the last to end restores it, to the value from before the first lift. If the flag no longer reads the lifted value at restore time, someone changed it: Watch leaves it as it is and says so. A failed restore stays active and is retried every sweep, with one history event per new error.
6. **Cost guard.** At most `QUIET_MAX_LIFTS` flags (default 5) are lifted at once across all cases; beyond that a lift is refused and the sweep counts it.
7. **Two providers** (Dave, 2026-12-30), `incidents/quiet_providers.py`:
   - **AWS AppConfig**, where Watch keeps its own flags. Locally (`QUIET_APPCONFIG_MODE=file`) a write edits the AppConfig Agent's local flags file. In AWS (`aws`) a write creates a hosted configuration version, guarded by the latest version number, and deploys it with `QUIET_APPCONFIG_STRATEGY_ID` (default `AppConfig.AllAtOnce`). The profile is freeform JSON. The platform's Terraform also writes that profile, so an apply during a lift reverts it; Watch then finds the flag changed and leaves it.
   - **LaunchDarkly**, which watched services are likely to use. A write is a semantic patch that changes the fallthrough variation in one environment; a flag that is off or serving a rollout is refused. Use a token whose custom role can only update `telemetry-quiet-mode-*` flags. Locally, `local/launchdarkly-standin/standin.py` (`make launchdarkly-standin`, :8015) speaks the subset Watch uses plus flag create, list and delete. Credentials are set by the person deploying, never by an assistant.
8. **Watch follows its own flag.** With `QUIET_LOGGING=1`, a logging filter drops records below the level in `telemetry-quiet-mode-watch`, read through the flag seam at most every 30 seconds.
9. **Surfaces.** Workspace action `telemetry` (lift or restore a service): API `case-actions:telemetry`, MCP `lift_telemetry`, `wt do telemetry`, and a Telemetry quiet mode panel on the case page. Lifts appear in the case detail (`telemetry_lifts`, detail only) and in `wt show`.
10. **Behind `telemetry_lifts`,** default off, on in `local/flags`. With it off nothing new is lifted, but existing lifts still end and restore.

**Consequences.**
- *Gain:* detailed telemetry exactly when a case needs it, without paying for it the rest of the time.
- *Gain:* a safe, visible example of the AI acting alone (ADR-087).
- *Cost:* the extra telemetry arrives only after the lift, so the first minutes of a case stay quiet.
- *Not built:* grading whether the extra telemetry helped the answer (proposed in the brief); trace sampling rates as a second flag value; collector-side drops.

**As built.** `incidents/quiet.py`, `incidents/quiet_providers.py`, `incidents/quiet_logging.py`, `QuietFlag` and `TelemetryLift` (migration `0017_quiet_mode`), the `telemetry_lift_max` timer, `flags.value`, `TelemetryForm` and the case page panel, `lift_telemetry`, the sweep step in `cadence.tick`, `make launchdarkly-standin`. Tests: `test_quiet.py`.
