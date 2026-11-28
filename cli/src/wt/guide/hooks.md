# Hooks, and the Sumo playbook pattern

ADR-073 (hooks), ADR-023 (signed event webhooks), ADR-066 (IRM paging).

**A hook** POSTs a case life-cycle event to another system, HMAC-signed
(`X-Watch-Signature: sha256=…`). It reacts; it never blocks or changes the case. It can be limited to
some events and to cases matching filters on source, service, customer, severity, tier or stage.
Failed deliveries retry with backoff, and every attempt is logged. Admins add and remove hooks.

    wt --as admin hooks events                    # the catalog: case.opened … case.closed, mode.race.*
    wt --as admin hooks add --url https://example.test/watch --secret <16+ chars> \
        --event case.promoted --event case.resolved --filter source=sumo --filter severity=P1,P2
    wt --as admin hooks                           # hooks and their recent deliveries
    wt --as admin hooks remove <id>

Every `case.*` event carries the case's snapshot: number, stage, tier, severity, source, service,
customer, supplier, outcome.

## Sumo Logic → Watch → Grafana IRM

A Sumo monitor's automation playbook calls Watch as its first step:

    POST /api/signals/sumo   (X-Watch-Webhook-Secret)
    {"alert_id": "...", "name": "<monitor>", "status": "Active", "description": "...",
     "alert_url": "https://...", "service": "...", "customer": "..."}

Watch answers at once, before assessing, with the case and its `page_group`. The playbook can end
there: Watch assesses, promotes and pages IRM itself. Only if Watch doesn't answer or errors does
the playbook page IRM directly, its dead man's switch, with alert uid `sumo-<alert_id>-T1`. That's
the key Watch pages with too, so if both fire, IRM shows one alert group. A retry of the same call
opens no second case, and the alert's Resolved notification finds the case it opened.
