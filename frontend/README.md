# Frontend: the public status page

Per **ADR-011**, this is the **read-only status page** (system health +
incident posture). The interactive working surface lives in Django (`/ui/...`).
Lineage: `gotoplanb/hermit-watch-gen` (§4.4).

## Plain HTML + one module (#75, ADR-072)
No framework and nothing from a CDN: the page has to render when everything around it is down.
`index.html` is the markup, `src/app.js` the behavior, and `status.css` is compiled from the Watch
theme by `make css` (commit it; `make css-check` and the pre-commit hook catch a stale one). Light and
dark follow the system, with a ◐ switch.

`src/app.js` listens on `GET /api/status/stream` (SSE, ADR-024), polling `GET /api/status` every 10s
where EventSource isn't available, and renders:

- **Honest degradation banner (ADR-005):** operational / degraded (a dependency is down) /
  unreachable ("follow your team's documented fallback"). `#banner[data-state]` says which. The
  static page staying up never implies liveness it doesn't have.
- **Report an incident / check a session (ADR-027):** the anonymous, throttled report endpoints.

`/api/status` is public and CORS-open (aggregate status only), so the page calls it from its own
origin.

## Run it
```bash
make status-page          # serves this dir at http://localhost:5173
# open http://localhost:5173  (expects the API at http://localhost:8010)
```
Point at a different API by editing `window.WATCH_API` in `index.html`.

## Production
`~/platform` `make deploy-frontend ENV=…` copies this directory to the env's S3 bucket, pins
`window.WATCH_API` in `index.html` (keep that assignment in the inline script) and invalidates
CloudFront. There's no build step beyond `make css`.
