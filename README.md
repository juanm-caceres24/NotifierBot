# NotifierBot

A **100% domain-agnostic**, modular, zero-dependency **Python 3.11+** engine for ingesting events from external sources (REST JSON APIs, inbound HTTP webhooks, or offline synthetic generators), filtering and routing them declaratively, formatting structured payloads, and delivering notifications (Discord Webhooks, console, and an extensible plugin registry for future channels).

## Features (`v1.0.1`)

- **Zero External Dependencies (Python 3.11+ Standard Library Only):** Zero `pip install`; designed to run 24/7 on a headless Debian Linux server over SSH / Cockpit.
- **Strictly Domain-Agnostic Core:** `src/notifierbot/` contains zero domain-specific logic or terminology. Connecting any external API, backup job, cron script, or companion alerting service (such as `TradingBot v1.0.0`) is done 100% via JSON files in gitignored `/configs/`.
- **Clean Core / Config Separation & Auto-Bootstrap:**
  - `.gitignore` ignores `/configs/`, `/data/`, `/logs/`, and `.env` while keeping `templates/configs/` versioned in Git.
  - Running `./scripts/run.sh` on a clean clone auto-bootstraps a valid empty `configs/notifier.json` (`sources: []`, `channels: []`, `routes: []`) and starts cleanly without crashing.
  - `./scripts/init_config.sh --with-demo` registers an offline synthetic demo safely and idempotently (never overwriting existing settings without `--force`).
- **Declarative 3-Layer Pipeline:**
  - **Sources (`SOURCE_REGISTRY`):** `http_json_poller` (incremental `cursor_param`, `"order": "asc" | "desc"`, dot-path extraction including embedded JSON strings, `skip_existing_on_first_run`, `max_event_age_sec`, optional post-delivery HTTP `ack`), `http_webhook_receiver` (embedded `ThreadingHTTPServer` on `POST /hooks/{source_id}` + `GET /health` with constant-time secret header auth), and `synthetic` (offline demo).
  - **Core (`NormalizedEvent`, `Router`, `StateStore`, `NotifierRunner`):** glob matching on `group_keys` & `tags`, strict raw-payload filters (`==`, `!=`, `>`, `>=`, `<`, `<=`, `in`, `not_in`, `contains`), per-channel delivery deduplication, optional per-route mentions, prefix-safe cursors, atomic `data/state.json` persistence (`os.replace`), and clean `SIGINT`/`SIGTERM` shutdown.
  - **Channels (`CHANNEL_REGISTRY`):** `discord_webhook` (structured Embeds with strict Discord API limit truncation `256/4096/1024/25/6000`, `200`/`204`, `429` `retry_after` handling, bounded exponential backoff on `5xx`/network errors, and strict webhook URL/token masking) and `console`.
- **Strict Configuration Validation (`ConfigError`):** Unknown JSON keys are rejected immediately; booleans are never coerced into numbers; URLs, hex colors, positive timeouts/intervals, secret invariants, unique IDs, and route cross-references are validated at load time.

## Quick Start

### Requirements
- Python 3.11+ (no external packages required)

### Run Full Offline Test Suite
```bash
./scripts/test.sh
```

### Instant Offline Demo (Zero Network, Zero Secrets)
```bash
# 1) Create local gitignored configs/ and register synthetic source -> console channel
./scripts/init_config.sh --with-demo

# 2) Run one poll cycle (or omit --once to run continuously)
./scripts/run.sh --once

# 3) Preview formatting without updating state or sending outbound network requests
./scripts/run.sh --dry-run --once
```

### Connecting Discord Webhooks, `TradingBot`, or Custom Scripts
```bash
# 1) Copy reference templates into local gitignored configs/ (not auto-registered)
./scripts/init_config.sh --copy-examples

# 2) Customize your source/channel JSONs under configs/ and register them in configs/notifier.json
#    (see docs/configuration-and-templates.md for complete ready-to-use recipes)

# 3) Export webhook/auth secrets into your shell environment
#    (NotifierBot reads os.environ; if using a chmod 600 .env file, source it first)
set -a && source .env && set +a

# 4) Verify Discord webhook connectivity before starting 24/7
./scripts/run.sh --test-send

# 5) Start continuous 24/7 loop (defaults to configs/notifier.json)
./scripts/run.sh
```

### CLI Reference
- `./scripts/run.sh [config]` — optional flags: `--dry-run`, `--test-send`, `--once`, `--max-cycles <N>`, `--quiet`, `--log-level <DEBUG|INFO|WARNING|ERROR|CRITICAL>`, `--version`.
- `./scripts/init_config.sh` — optional flags: `--config <path>`, `--with-demo`, `--copy-examples`, `--force`, `--quiet`.

## Documentation

All project specifications, architecture contracts, and setup recipes live in [`docs/`](docs/):

- [`docs/00-project-specification.md`](docs/00-project-specification.md) — Engineering principles, 3-layer architecture summary, and milestone roadmap.
- [`docs/01-git-workflow.md`](docs/01-git-workflow.md) — Simplified Solo Git Flow, Conventional Commits, and release conventions.
- [`docs/02-architecture-and-pipeline.md`](docs/02-architecture-and-pipeline.md) — Detailed source/core/channel contracts, prefix-safe cursor & `ack` semantics, and plugin extension guide.
- [`docs/configuration-and-templates.md`](docs/configuration-and-templates.md) — Complete JSON schema & formatter reference, step-by-step Discord Webhook guide, multi-channel `TradingBot` routing recipe, bash/cron webhook push examples, and Debian headless `nohup` scripts.
