# Watch — local developer workflow.
# Goal: everything runs local — unit + integration tests, manual use, and OTel
# telemetry visible in the local Watchtower (LGTM) stack.
#
# `make help` is auto-generated: any target with a `## description` after its
# colon shows up in the list. Add the comment when you add a target — that's the
# only maintenance the help needs (no hand-curated echo list to drift).

PY := python3.12
VENV := backend/.venv
PYTEST := $(VENV)/bin/pytest

.PHONY: feed-key help manual-page lock verify-engine css css-watch css-check duo-open duo-screens mcp-dev venv test e2e a11y demo dev infra status-page up down logs seed seed-dev seed-incidents seed-assessments seed-operations eval-triage operations migrate-dev smoke cli-keys cli-install cli-test \
        coverage sonar-scan sonar-scan-only install-hooks integration clean \
        tunnel-domain tunnel-up tunnel-down tunnel-status

# Env for running the backend on the HOST against compose-provided infra. This is the
# primary local loop here: it needs no image-registry/PyPI egress (only the cached
# postgres/valkey/appconfig images), and exports OTel to the existing Watchtower.
comma := ,
# Tunnel host from .env (TUNNEL_DOMAIN), if set — lets the ngrok dev tunnel's Host pass Django's
# ALLOWED_HOSTS / CSRF checks. Empty when no tunnel is configured (no effect on the plain loop).
TUNNEL_HOST := $(shell test -f .env && sed -n 's/^TUNNEL_DOMAIN=//p' .env | tr -d '"' | head -1)
# Paging topic secret from .env (ADR-013) — salts ntfy topic names so they're not guessable from the
# public source. Empty when unset (plain topics). Kept in gitignored .env, never in this file.
NTFY_TOPIC_SECRET := $(shell test -f .env && sed -n 's/^NTFY_TOPIC_SECRET=//p' .env | tr -d '"' | head -1)
# Seeded tier-user password from .env (ADR-008) — the e2e smoke logs in as a tier user, so it must
# match whatever seed_demo applied. Empty here → the e2e recipe falls back to the dev default 'watch'.
SEED_USER_PASSWORD := $(shell test -f .env && sed -n 's/^SEED_USER_PASSWORD=//p' .env | tr -d '"' | head -1)
# Webhook secrets from .env, if set. A tunnel exposes the dev server, so .env's values win over the
# guessable defaults; the checks secret falls back to the intake secret (as the e2e smoke does),
# `make cli-keys` hands the intake secret to wt, and the e2e smoke uses it too.
INTAKE_WEBHOOK_SECRET := $(shell test -f .env && sed -n 's/^INTAKE_WEBHOOK_SECRET=//p' .env | tr -d '"' | head -1)
CHECKS_WEBHOOK_SECRET := $(shell test -f .env && sed -n 's/^CHECKS_WEBHOOK_SECRET=//p' .env | tr -d '"' | head -1)

HOSTENV := DJANGO_SECRET_KEY=dev DJANGO_DEBUG=1 \
  $(if $(NTFY_TOPIC_SECRET),NTFY_TOPIC_SECRET=$(NTFY_TOPIC_SECRET)) \
  DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,host.docker.internal$(if $(TUNNEL_HOST),$(comma)$(TUNNEL_HOST)) \
  $(if $(TUNNEL_HOST),CSRF_TRUSTED_ORIGINS=https://$(TUNNEL_HOST)) \
  POSTGRES_HOST=localhost POSTGRES_PORT=5433 \
  VALKEY_URL=redis://localhost:6380/0 \
  APPCONFIG_AGENT_URL=http://localhost:2772 FLAGS_PROVIDER=appconfig \
  CONDUCT_BASE_URL=http://localhost:8000 \
  INTAKE_WEBHOOK_SECRET=$(or $(INTAKE_WEBHOOK_SECRET),dev-webhook-secret) \
  CHECKS_WEBHOOK_SECRET=$(or $(CHECKS_WEBHOOK_SECRET),$(INTAKE_WEBHOOK_SECRET),dev-webhook-secret) \
  WEBHOOK_ECHO_SECRET=dev-echo-secret SESSION_USER_HMAC_KEY=dev-hmac-key API_KEY_SECRET=dev-api-key-secret \
  OTEL_ENABLED=1 OTEL_SERVICE_NAME=watch-backend OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318

# Seed the DB applying .env's SEED_USER_PASSWORD / SEED_ADMIN_PASSWORD. settings read os.environ only
# and HOSTENV doesn't carry the seed passwords, so we source .env first (then $(HOSTENV) overrides the
# infra vars back to localhost). Shared by `dev` and `seed-dev` so a `make dev` restart keeps rotated
# creds instead of silently resetting them to the watch/admin defaults.
SEED_CMD = cd backend && { set -a; test -f ../.env && . ../.env; set +a; } && $(HOSTENV) .venv/bin/python manage.py seed_demo

help: ## Show this list (any target with a trailing comment)
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | sort | \
	  awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-16s\033[0m %s\n",$$1,$$2}'
	@echo ""
	@echo "Watchtower Grafana (existing): http://localhost:3000  -> Explore -> Tempo (service watch-backend)"
	@echo "App / browsable API:           http://localhost:8010/api/  (login t1a..t3b / admin; pw from SEED_USER_PASSWORD/SEED_ADMIN_PASSWORD in .env)"

venv:
	$(PY) -m venv $(VENV)
	$(VENV)/bin/pip install -q --upgrade pip
	$(VENV)/bin/pip install -q -r backend/requirements.lock

infra: ## Start only Postgres/Valkey/AppConfig in Docker
	@test -f .env || cp .env.example .env
	docker compose up -d postgres valkey appconfig-agent

# Serve the plain-HTML status page (ADR-011). Expects the API on :8010.
jira-standin: ## A local stand-in for Jira's REST API v2 on :8014 for the answer's "open a bug" route (ADR-086; set JIRA_URL=http://localhost:8014)
	python3 local/jira-standin/standin.py --port 8014 --data local/jira-standin/issues.json

launchdarkly-standin: ## A local stand-in for LaunchDarkly's flag API on :8015 for telemetry quiet mode (ADR-088; set LAUNCHDARKLY_URL=http://localhost:8015)
	python3 local/launchdarkly-standin/standin.py --port 8015 --data local/launchdarkly-standin/flags.json

status-page: ## Serve the status page (plain HTML/JS, no CDN) on :5173 (API on :8010)
	@echo "status page -> http://localhost:5173  (API at http://localhost:8010)"
	cd frontend && python3 -m http.server 5173

# One-command working loop (no image build): infra in Docker, app on the host.
manual-page: ## Build the operating manual's reading page (with Listen) from docs/operating-manual.md -> .bin/
	python3 docs/manual-page/build.py docs/operating-manual.md .bin/watch-operating-manual.html docs/manual-page/template.html

# TLA+ model of the cloud escalation engine (F-084): TLC checks every interleaving of the ASL,
# the Lambdas, stale views and timeouts against the invariants in escalation/spec. Runs in a
# Java container so nothing is installed on the host; the jar is pinned by sha256.
TLA_VERSION ?= 1.8.0
TLA_SHA256 ?= b6cd3c359d6b9f5ee8af6699fb8e0e87606cbbff644954fbe79fd8f4b68da6f7
TLA_JAR := .bin/tla/tla2tools-$(TLA_VERSION).jar
TLA_IMAGE ?= eclipse-temurin:21-jre
TLA_SPEC ?= EscalationEngine
TLA_CFG ?= $(TLA_SPEC).cfg

$(TLA_JAR):
	mkdir -p .bin/tla
	curl -sSL -o $@.tmp https://github.com/tlaplus/tlaplus/releases/download/v$(TLA_VERSION)/tla2tools.jar
	echo "$(TLA_SHA256)  $@.tmp" | shasum -a 256 -c - && mv $@.tmp $@

verify-engine: $(TLA_JAR) ## Model-check the escalation engine with TLC (TLA+, F-084); TLA_CFG=other.cfg to vary it
	@# The model's interface constants must match the API, MCP and wt first (ADR-080).
	cd backend && .venv/bin/pytest -q -p no:cacheprovider incidents/tests/test_engine_conformance.py
	docker run --rm -v "$(CURDIR):/w" -w /w/escalation/spec $(TLA_IMAGE) \
	  java -XX:+UseParallelGC -cp /w/$(TLA_JAR) tlc2.TLC -workers auto -metadir /tmp/tlc -noGenerateSpecTE \
	  -config $(TLA_CFG) $(TLA_SPEC).tla

lock: ## Re-pin backend/requirements.lock to what the venv runs (after changing requirements.txt and testing)
	uv pip freeze --python $(VENV)/bin/python > .bin/installed.txt
	cd backend && uv pip compile requirements.txt -c ../.bin/installed.txt --universal --python-version 3.12 -o requirements.lock --no-header -q

css: ## Compile the theme (Tailwind standalone CLI, pinned + checksummed; no Node): /ui/ watch.css + the status page's status.css
	scripts/tailwind.sh
	scripts/tailwind.sh -o $(CURDIR)/frontend/status.css --content '../../frontend/index.html,../../frontend/src/*.js'

css-watch: ## Recompile the /ui/ theme on every template change
	scripts/tailwind.sh --watch

css-check: ## Fail if the committed watch.css is stale (templates changed without make css)
	@scripts/tailwind.sh -o $(CURDIR)/.bin/watch-check.css >/dev/null 2>&1
	@cmp -s .bin/watch-check.css backend/incidents/static/incidents/watch.css && echo "watch.css is fresh" || { echo "watch.css is stale: run make css" >&2; exit 1; }
	@scripts/tailwind.sh -o $(CURDIR)/.bin/status-check.css --content '../../frontend/index.html,../../frontend/src/*.js' >/dev/null 2>&1
	@cmp -s .bin/status-check.css frontend/status.css && echo "status.css is fresh" || { echo "status.css is stale: run make css" >&2; exit 1; }

dev: venv infra ## PRIMARY local loop — infra in Docker + backend on host (:8010): migrate+seed+runserver
	@echo "Waiting for Postgres on :5433..."
	@for i in $$(seq 1 30); do nc -z localhost 5433 && break; sleep 1; done
	cd backend && $(HOSTENV) .venv/bin/python manage.py migrate
	$(SEED_CMD)
	cd backend && { set -a; test -f ../.env && . ../.env; set +a; } && $(HOSTENV) .venv/bin/python manage.py runserver 0.0.0.0:8010

serve: ## Restart only the backend's runserver (:8010) with .env, after `make dev` has set things up
	cd backend && { set -a; test -f ../.env && . ../.env; set +a; } && $(HOSTENV) .venv/bin/python manage.py runserver 0.0.0.0:8010

mcp-dev: venv infra ## Run the MCP server (:8011) against the make-dev DB; wm_ keys from `make cli-keys` work (ADR-038/068)
	cd backend && { set -a; test -f ../.env && . ../.env; set +a; } && $(HOSTENV) ESCALATION_LOCAL_MODE=1 .venv/bin/python manage.py mcp --port 8011

test: venv ## Run hermetic unit tests (no Docker)
	cd backend && .venv/bin/pytest

# Post-deploy functional smoke (Playwright). Defaults hit the `make dev` loop; override
# E2E_BASE / E2E_STATUS / E2E_SECRET to run against staging (the pipeline Smoke stage does).
E2E_BASE ?= http://localhost:8010
E2E_STATUS ?= http://localhost:5173
E2E_SECRET ?= $(or $(INTAKE_WEBHOOK_SECRET),dev-webhook-secret)
# Login the smoke uses (must match the seeded DB). Password from .env's SEED_USER_PASSWORD, else 'watch'.
E2E_USER ?= t1a
E2E_PASSWORD ?= $(or $(SEED_USER_PASSWORD),watch)
# Suite tiering (#30): local runs skip @staging-only tests; the staging Smoke stage overrides
# E2E_GREP="" (or --grep="@local|@staging") to run the full superset.
E2E_GREP ?= --grep-invert=@staging
# Browser provisioning is OPT-IN. Default 0 = never run `npx playwright install`, because on some
# macOS setups its unzip hangs forever (download finishes, extraction freezes). Local dev seeds
# browsers out-of-band with `ditto` (see e2e/README.md), so the installer is never needed and a
# plain `make e2e` / `git commit` can't hang. Opt in with E2E_INSTALL=1 only where the installer
# actually works (Linux, or a Mac you've verified). CI is unaffected — the pipeline Smoke stage
# (platform modules/pipeline/smoke.tf) uses the prebuilt playwright image and never calls this.
E2E_INSTALL ?= 0

# Record release demo videos from the versioned storyboards (shot-scraper video -> webm + mp4).
# Needs the local stack up (make dev + make status-page) and shot-scraper installed
# (`uv tool install shot-scraper`; seed its Playwright browser out-of-band — see storyboards/README.md).
DEMO_OUT ?= /tmp/watch-demos
demo: ## Record release demo videos from storyboards (shot-scraper; needs make dev + make status-page)
	@command -v shot-scraper >/dev/null || { echo "shot-scraper not installed (uv tool install shot-scraper); see storyboards/README.md"; exit 1; }
	@mkdir -p $(DEMO_OUT)
	@storyboards/prepare.sh
	@for s in storyboards/*.yml; do \
	  user=$$(sed -n 's/^# as: \([a-z0-9]*\).*/\1/p' $$s | head -1); \
	  auth=""; [ -f .bin/demo-auth-$$user.json ] && auth="--auth .bin/demo-auth-$$user.json"; \
	  echo "recording $$s $$user"; \
	  shot-scraper video $$s $$auth -o $(DEMO_OUT)/$$(basename $$s .yml).webm --mp4 || exit 1; \
	done
	@echo "demos -> $(DEMO_OUT)"

e2e: ## Playwright post-deploy smoke (defaults to the make-dev loop; override E2E_* for staging)
	@cd e2e && npm install --silent \
	  && { [ "$(E2E_INSTALL)" != 1 ] || npx playwright install chromium chromium-headless-shell; } \
	  && SMOKE_USER=$(E2E_USER) SMOKE_PASSWORD='$(E2E_PASSWORD)' \
	     BASE_URL=$(E2E_BASE) STATUS_URL=$(E2E_STATUS) INTAKE_WEBHOOK_SECRET=$(E2E_SECRET) npx playwright test $(E2E_GREP)

a11y: ## Accessibility scan only (axe-core vs WCAG 2.1 AA, mobile + desktop — ADR-039)
	@$(MAKE) e2e E2E_GREP=--grep=@a11y

# Run hermetic units under coverage; writes backend/coverage.xml (Cobertura) and a
# terminal summary. Fails if total coverage < 90% (the gate, in pyproject.toml).
coverage: venv ## Run units under coverage; fails if < 90% (the gate)
	# --reruns 1 is a GATE-ONLY stopgap for the elusive flaky #38 (not reproduced in ~95 runs incl. a
	# 25-run --cov sweep). A real regression fails BOTH attempts so nothing genuine is masked; only a
	# spurious flake gets one retry. Plain `make test` has no --reruns, so local dev still surfaces it.
	cd backend && .venv/bin/pytest --cov --cov-report=xml --cov-report=term -q --reruns 1 --reruns-delay 0

# Static analysis + coverage to the local Watchtower SonarQube (:9000). Reads
# SONAR_TOKEN from .env. Runs the scanner with backend/ as the base dir and waits for
# the quality gate (sonar.qualitygate.wait in sonar-project.properties), so a red gate
# exits non-zero. Results at http://localhost:9000/dashboard?id=watch
sonar-scan: coverage sonar-scan-only ## Coverage + SonarQube scan (local Watchtower :9000, project watch)

# Scan using the already-generated backend/coverage.xml (used by the pre-commit hook,
# which runs coverage itself first). Memory caps: with SonarQube and the other local stacks sharing
# Docker's 8 GB, an uncapped scanner (JVM + a 2.2 GB Node worker) was OOM-killed (exit 137) and took
# the SonarQube server down with it (2026-12-30).
sonar-scan-only:
	@if [ -z "$$SONAR_TOKEN" ] && ! grep -q '^SONAR_TOKEN=' .env 2>/dev/null; then \
		echo "Set SONAR_TOKEN in .env (generate at http://localhost:9000)"; exit 1; \
	fi
	@set -a; . ./.env; set +a; \
	cd backend && docker run --rm \
		-e SONAR_HOST_URL=http://host.docker.internal:9000 \
		-e SONAR_TOKEN=$$SONAR_TOKEN \
		-e SONAR_SCANNER_JAVA_OPTS=-Xmx768m \
		-v "$$(pwd):/usr/src" \
		sonarsource/sonar-scanner-cli:latest -Dsonar.javascript.node.maxspace=1024

# Install the versioned git hooks (coverage + Sonar gates on commit).
install-hooks: ## Install the pre-commit quality gates (coverage + Sonar)
	git config core.hooksPath .githooks
	@chmod +x .githooks/* 2>/dev/null || true
	@echo "git hooks installed (core.hooksPath=.githooks)"

up: ## Full containerized stack (needs registry/PyPI egress; for CI / normal net)
	@test -f .env || cp .env.example .env
	docker compose up -d --build
	@echo "Stack up. App http://localhost:8010/api/  •  traces in Watchtower Grafana http://localhost:3000"

logs: ## Tail the backend container logs (make up)
	docker compose logs -f backend

seed: ## Reseed the containerized (make up) DB
	docker compose exec backend python manage.py seed_demo

# Dev peer of `make seed`. `make seed` execs the *containerized* backend (make up); the make-dev loop
# runs the backend on the HOST venv with no backend container, so `docker compose exec backend` fails
# ("service backend is not running"). This reseeds the host-venv DB and, crucially, sources .env so a
# rotated SEED_USER_PASSWORD / SEED_ADMIN_PASSWORD actually applies (settings read os.environ only, and
# HOSTENV doesn't carry them). $(HOSTENV) after the source overrides infra vars back to localhost.
seed-dev: venv infra ## Reseed the make-dev (host-venv) DB, applying SEED_USER/ADMIN_PASSWORD from .env
	@echo "Waiting for Postgres on :5433..."
	@for i in $$(seq 1 30); do nc -z localhost 5433 && break; sleep 1; done
	$(SEED_CMD)

seed-env-dev: venv infra ## Seed ~24h of env status snapshots + digests (the environments screen, ADR-043)
	$(subst seed_demo,seed_env_ops,$(SEED_CMD))

SCENARIO_FILE ?= ../local/fixtures/incident-examples.json
migrate-dev: venv infra ## Apply database migrations to the host development stack
	$(subst seed_demo,migrate,$(SEED_CMD))

seed-assessments: venv infra ## Load fictional assessment workflow examples (no external notifications)
	$(subst seed_demo,seed_assessments,$(SEED_CMD))

seed-incidents: venv infra ## Load local example incidents + linked Problems/RCAs (preserves existing records)
	$(subst seed_demo,seed_incident_examples "$(SCENARIO_FILE)",$(SEED_CMD))

smoke: ## Push an incident through the intake webhook
	curl -fsS -X POST http://localhost:8010/api/intake/webhook \
	  -H "X-Watch-Webhook-Secret: $$(grep INTAKE_WEBHOOK_SECRET .env | cut -d= -f2)" \
	  -H "Content-Type: application/json" \
	  -d '{"source":"sumo","title":"Smoke: cpu high on web-2","source_event_id":"smoke-1","payload":{"host":"web-2"}}' \
	  && echo "" && echo "OK — see it at http://localhost:8010/api/incidents/"

# Integration tests (spec §6): real Postgres + AppConfig Agent + Step Functions Local.
# Tests run on the host venv against the running infra; SFN Local is best-effort
# (the test skips if its container can't start, e.g. no registry egress).
integration: venv infra ## Integration tests vs running infra (Postgres, AppConfig, [SFN if up])
	-docker compose --profile integration up -d stepfunctions-local
	@echo "Giving Step Functions Local a moment (skipped if unavailable)..."
	@for i in $$(seq 1 15); do nc -z localhost 8083 && break; sleep 1; done; true
	cd backend && DJANGO_SETTINGS_MODULE=config.settings_integration \
	  POSTGRES_HOST=localhost POSTGRES_PORT=5433 VALKEY_URL=redis://localhost:6380/0 \
	  APPCONFIG_AGENT_URL=http://localhost:2772 \
	  .venv/bin/pytest -m integration -p no:cacheprovider

# --- AWS Emulator (opt-in, ADR-067; local/aws-emulator/README.md) ---
# Pinned on purpose: it releases several times a day. Bump, then rerun emulator-test + -probe.
EMULATOR_VERSION ?= 1.0.587
EMULATOR_PORT ?= 9297
EMULATOR_ARCH := $(if $(filter arm64 aarch64,$(shell uname -m)),aarch64,x86_64)
EMULATOR_IMAGE := watch-aws-emulator:$(EMULATOR_VERSION)

emulator-build: ## Build the pinned AWS Emulator image (local Docker build; may need a macOS approval)
	docker build -t $(EMULATOR_IMAGE) --build-arg VERSION=$(EMULATOR_VERSION) \
	  --build-arg ARCH=$(EMULATOR_ARCH) local/aws-emulator

emulator-up: ## Start the AWS Emulator on 127.0.0.1:$(EMULATOR_PORT) (telemetry off; state in memory)
	@docker image inspect $(EMULATOR_IMAGE) >/dev/null 2>&1 || $(MAKE) emulator-build
	@mkdir -p $(HOME)/.aws/emulator
	@docker stop watch-aws-emulator >/dev/null 2>&1 || true
	docker run -d --rm --name watch-aws-emulator --memory=2g --memory-swap=2g \
	  -p 127.0.0.1:$(EMULATOR_PORT):$(EMULATOR_PORT) -e HOME="$(HOME)" -e EMULATOR_TELEMETRY=off \
	  -v "$(HOME)/.aws/emulator:$(HOME)/.aws/emulator" --add-host host.docker.internal:host-gateway \
	  $(EMULATOR_IMAGE) -p $(EMULATOR_PORT) >/dev/null
	@for i in $$(seq 30); do curl -sf --cacert $(HOME)/.aws/emulator/$(EMULATOR_PORT)/ca.pem \
	  https://127.0.0.1:$(EMULATOR_PORT)/__admin/health >/dev/null 2>&1 && break; sleep 1; done
	@echo "AWS Emulator $(EMULATOR_VERSION) up on https://127.0.0.1:$(EMULATOR_PORT); source local/aws-emulator/env.sh"

emulator-down: ## Stop the AWS Emulator (wipes its in-memory state)
	-docker stop watch-aws-emulator

emulator-test: venv ## Integration tests marked `emulator` (today: the SQS worker path)
	cd backend && DJANGO_SETTINGS_MODULE=config.settings_integration \
	  POSTGRES_HOST=localhost POSTGRES_PORT=5433 VALKEY_URL=redis://localhost:6380/0 \
	  EMULATOR_PORT=$(EMULATOR_PORT) .venv/bin/pytest -m emulator -p no:cacheprovider

emulator-probe: venv ## Can the AWS Emulator run Watch's escalation Lambdas yet? (prints READY / NOT YET)
	@. local/aws-emulator/env.sh && $(VENV)/bin/python local/aws-emulator/probe_lambda.py

duo-open: ## Open Watch in the "Watch Duo" iPhone simulator to sign in once (watch#75)
	@local/duo/capture.sh open

duo-screens: ## Screenshot /ui/ on the iPhone Duo simulator: outer, inner portrait, inner landscape (DUO_PAGES, DUO_OUT)
	@local/duo/capture.sh

down: ## Stop the stack and remove volumes
	docker compose --profile integration down -v

clean: down ## down + remove the venv
	rm -rf $(VENV)

# --- dev tunnels (ngrok): on-demand basic-auth'd public ingress (local/tunnel) ---
# Two tunnels: watch -> :8010 (make dev), status -> :5173 (make status-page). Scope any target with
# TUN=watch|status|both (default both), e.g. `make tunnel-up TUN=status`.
TUN ?= both
tunnel-domain: ## Reserve ngrok tunnel domain(s) from .env (Terraform; needs NGROK_API_KEY). TUN=watch|status|both
	local/tunnel/tunnel.sh domain $(TUN)
tunnel-up: ## Start ngrok tunnel(s) (basic-auth); prints the URL(s). TUN=watch|status|both
	local/tunnel/tunnel.sh up $(TUN)
tunnel-down: ## Stop ngrok tunnel(s). TUN=watch|status|both
	local/tunnel/tunnel.sh down $(TUN)
tunnel-status: ## Show tunnel(s) up/down. TUN=watch|status|both
	local/tunnel/tunnel.sh status $(TUN)

# Persistent worker; local outbox deadlines do not depend on an open browser.
operations: ## Process diagnostic jobs, communication deadlines and local escalation timers
	$(subst seed_demo,operations_tick --loop,$(SEED_CMD))

seed-operations: ## Add fictional end-to-end operations scenarios and a live Watchtower check
	$(subst seed_demo,seed_operations,$(SEED_CMD))

eval-triage: ## Gate the triage AI fallback on its eval set vs the baseline (needs Conduct; UPDATE_BASELINE=1 records one; MODEL=x compares a model) (ADR-075)
	@$(subst .venv/bin/python,OTEL_ENABLED=0 .venv/bin/python,$(subst seed_demo,eval_triage$(if $(UPDATE_BASELINE), --update-baseline)$(if $(MODEL), --model $(MODEL)),$(SEED_CMD)))

# The wt development CLI (ADR-056): cli/ is its own stdlib-only package.
FEED_SLUG ?= acme
FEED_NAME ?= Acme (demo)
FEED_CUSTOMER ?= acme-co
feed-key: ## Add a demo status-feed subscriber if missing and write its wf_ key to ~/.config/watch/feed-$(FEED_SLUG).key (ADR-078; docs/feeds)
	$(subst seed_demo,feed_key $(FEED_SLUG) --write $(HOME)/.config/watch/feed-$(FEED_SLUG).key --create "$(FEED_NAME)" --customer $(FEED_CUSTOMER),$(SEED_CMD))

cli-keys: ## Write every local user's wm_ key to ~/.config/wt/keys.json (wt --as <user>)
	$(subst seed_demo,cli_keys --write $(HOME)/.config/wt/keys.json --server http://localhost:8010,$(SEED_CMD))

cli-install: ## Put wt on your PATH (editable: edits take effect at once)
	uv tool install --force -e ./cli

cli-test: ## The wt CLI's own tests
	cd cli && uv run --with pytest pytest -q

publication-test: ## Verify the local source-publication guard (no network)
	python3 -m unittest discover -s scripts/tests -v
