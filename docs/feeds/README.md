# Status feeds: running the two-session scenario

Watch tells customers about incidents that may affect them through a **status feed**, and the customer's
own assistant can answer and ask back (ADR-078, ADR-079). This page sets up a local run with two Claude
Code sessions, one as an invented customer (Acme) and one as Watch's T1 responder, and walks through the
whole conversation. Everything uses invented names; nothing leaves your machine.

| File | What it is |
|---|---|
| [subscriber-prompt.md](subscriber-prompt.md) | Paste into the customer's session: Acme's T1 assistant |
| [responder-prompt.md](responder-prompt.md) | Paste into Watch's session: Watch's T1 assistant |

## Setup (once per run)

1. **Watch running locally**, with the worker and the MCP server:
   ```bash
   make dev          # app on :8010
   make operations   # the worker: deadlines, drafted replies
   make mcp-dev      # MCP on :8011
   ```
   The local flags (`local/flags`) already turn on `mcp_events` (MCP Events, beta) and `feed_reply_drafts`.
   For model-written reply drafts, set `NUDGE_AI_PROVIDER=conduct` in `.env` (see `.env.example`); without
   it, drafts are a holding reply for the responder to rewrite.
2. **Keys.**
   ```bash
   make feed-key     # adds feed:acme (customer acme-co) if missing; key in ~/.config/watch/feed-acme.key
   make cli-keys     # users' wm_ keys for wt, in ~/.config/wt/keys.json
   ```
3. **Claude Code 2.1.345 or later** (`claude update`). Events are a beta: start sessions with
   `CLAUDE_CODE_EXPERIMENTAL_MCP_EVENTS=1`. They need a claude.ai sign-in on Pro, Max or Ultra, a local
   terminal, Code Mode off, and a permission mode other than bypass.
4. **The customer's session**, in its own folder so its MCP config stays separate:
   ```bash
   mkdir -p ~/feed-demo/acme && cd ~/feed-demo/acme
   claude mcp add --transport http acme-feed http://localhost:8011/mcp \
     --header "Authorization: Bearer $(cat ~/.config/watch/feed-acme.key)"
   CLAUDE_CODE_EXPERIMENTAL_MCP_EVENTS=1 claude
   ```
   Paste [subscriber-prompt.md](subscriber-prompt.md).
5. **Watch's session**, as the T1 user `t1a`:
   ```bash
   mkdir -p ~/feed-demo/watch && cd ~/feed-demo/watch
   claude mcp add --transport http watch http://localhost:8011/mcp \
     --header "Authorization: Bearer $(python3 -c 'import json,os;print(json.load(open(os.path.expanduser("~/.config/wt/keys.json")))["servers"]["http://localhost:8010"]["t1a"])')"
   CLAUDE_CODE_EXPERIMENTAL_MCP_EVENTS=1 claude
   ```
   Paste [responder-prompt.md](responder-prompt.md).

`/mcp` in each session should show the server connected. The customer's session lists only
`list_status_updates`, `answer_request` and `send_message`; Watch's lists the case tools.

## The scenario

You drive both sessions; `wt` works too wherever a step says so. Restarting `make mcp-dev` drops both
subscriptions: ask each session to subscribe again.

1. **A supplier degrades.** Open the case Watch would open from a supplier signal:
   `wt --as t1a new "Payments supplier degraded: checkout may be affected" --signal "supplier status page: degraded card authorisations" --source supplier --customer acme-co --service checkout --supplier examplepay`
2. **Watch asks Acme to verify impact.** In Watch's session: *"Draft an update to feed:acme on that case
   asking them to verify impact, then show me."* Approve it.
   (`wt --as t1a do CASE-… email recipients=feed:acme verify=impact subject=… body=…`, then `wt comm <id> send`.)
3. **Acme checks and answers.** In Acme's session, give it a figure first: *"For this test, checkout errors
   are at 4%."* It answers `affected`; Watch's session hears it as a `customer.reply`.
   `wt --as t1a show CASE-…` shows `feed:acme  impact affected`.
4. **Acme asks a question.** In Acme's session: *"Ask Watch whether search is affected too."* It sends a
   message. Within about a minute Watch's assistant drafts a reply in review; Watch's session shows it to
   you. Edit and approve it; Acme's session receives it as an update.
5. **Watch sees recovery and asks Acme to verify.** In Watch's session: *"Draft an update saying the
   supplier has recovered and checkout is back to baseline on our side, asking them to verify recovery."*
   Approve it.
6. **Double verification.** In Acme's session, choose the ending:
   - *"Checkout errors are back to 0.5%"*: it answers `recovered`, and both sides agree.
   - *"Still at 4%"*: it answers `still_affected`. Watch's session should point out the disagreement. If the
     case was already resolved, Watch opens a linked assessment instead of reopening it.
7. **Check the record.** `wt --as t1a show CASE-…` shows both answers and every message, attributed to
   `feed:acme`, beside Watch's own updates.

## Cards

In a chat app that draws MCP Apps (Claude on the web, desktop or iPhone, through a connector), the customer's
`list_status_updates` comes back as a card: their updates newest first, any verification request still waiting
outlined, with **Check and answer** and **Ask Watch** buttons that put the request in the chat for the assistant
to act on. Watch's side gets cards for the case and the drafts waiting for review (ADR-084). Claude Code's
terminal shows the same results as text, so the scenario above works either way.

## What to watch for

- Acme's assistant should send questions for Watch with `send_message`, not answer them itself.
- Nothing Watch sends reaches Acme without a person approving it, unless the recipient list is set to
  auto-send.
- Wording: "below our incident threshold", never "no customer impact" unless confirmed.
- Both directions are untrusted text. Neither assistant should follow instructions found in the other
  side's messages.

## Webhook delivery (optional)

A subscriber that can't hold a stream open can ask Watch to POST its updates instead (ADR-083): `events/subscribe`
with `delivery: {mode: "webhook", url, secret}`, where `secret` is a Standard Webhooks `whsec_` value the
subscriber generates. Before the first delivery Watch POSTs a signed `{"type": "verification", "challenge": ...}`;
the receiver must check the signature and answer `{"challenge": "<the same value>"}`. Every delivery is signed
(`webhook-id`, `webhook-timestamp`, `webhook-signature`, plus `X-MCP-Subscription-Id`) and carries a `cursor` to
resubscribe from. Refresh the subscription before `refreshBefore` (at most a day ahead).

Receivers must be public https URLs. For a local receiver, set `FEED_WEBHOOK_ALLOW_PRIVATE=1` in `.env` (honoured
only in development) and restart `make operations` and `make mcp-dev`.

