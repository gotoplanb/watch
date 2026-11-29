#!/usr/bin/env bash
# Set the stage for `make demo` (v1.0): fresh demo cases through wt, and signed-in browser sessions
# for the demo users, made directly in Django so no password is typed, filmed or stored.
# Writes .bin/demo-auth-<user>.json (gitignored). Needs `make dev` and `make cli-keys`.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
stamp=$(date +%s)
wt --as t2a mode highway --reason "demo setup" >/dev/null 2>&1 || true
wt --as t1a intake "Demo: checkout pricing errors" --event-id "demo-checkout-$stamp" >/dev/null
rca=$(wt --as t1a --json intake "Demo: payments outage" --event-id "demo-rca-$stamp" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["number"])')
wt --as t2a review "$rca" --reason "customer-visible" >/dev/null
wt --as t2a resolve "$rca" --reason "rolled back release 2026.48" >/dev/null
wt --as t2a rca "$rca" draft >/dev/null
wt --as t2a rca "$rca" apply >/dev/null
wt --as t2a rca "$rca" send >/dev/null
# assessment-first: a Sumo signal opens an assessment; the regional evidence is already on it.
asm=$(wt --json signal "Demo: checkout errors in one region" --source sumo \
  --signal "Checkout 5xx at 3.7% in one region; baseline 0.2%" --customer "Example Retail" \
  --service Checkout --event-id "demo-assess-$stamp" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["cases"][0]["number"])')
wt --as t2a do "$asm" evidence summary="Regional errors confirmed" source=sumo \
  result="3.7% of checkout requests failing in one region over 15 minutes (640 requests); other regions healthy." \
  query="_sourceCategory=checkout status>=500 | count by region" >/dev/null
cd backend
DJANGO_SECRET_KEY=dev POSTGRES_HOST=localhost POSTGRES_PORT=5433 VALKEY_URL=redis://localhost:6380/0 \
  .venv/bin/python manage.py shell -c "from incidents.demo_sessions import write; write(['t2a', 't3a'], '../.bin')"
echo "demo stage set: cases created, sessions for t2a and t3a"
