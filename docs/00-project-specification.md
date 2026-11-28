# Project Specification — NotifierBot

This document is the single source of truth for the requirements, architectural decisions, JSON schemas, plugin contracts, and milestone roadmap of **NotifierBot**.

---

## 1. Vision & Engineering Principles

Build a **100% domain-agnostic, modular, 24/7 event ingestion, filtering, formatting, and notification delivery engine** in modern **Python (3.11+)**.

Core engineering standards:
- **Zero external dependencies (Python 3.11+ Standard Library only):** Uses only stdlib (`urllib.request`, `http.server`, `json`, `argparse`, `signal`, `dataclasses`, `pathlib`, `threading`, `unittest`, etc.). Zero `pip install`; designed to run 24/7 on a headless Debian Linux server over SSH / Cockpit.
- **Strictly domain-agnostic core:** `src/notifierbot/` contains zero domain-specific logic or terminology. Connecting any external system — REST APIs, cron scripts, backup jobs, server monitors, or companion alerting services — is done exclusively through JSON configuration files under gitignored `/configs/`.
- **Strict scope (YAGNI):** Ingest events, filter/route them, format payloads, and deliver notifications (plus an optional generic post-delivery HTTP `ack` callback). No interactive chat bots, no Discord Gateway/WebSocket slash commands, and no external business action execution.
- **Clean core / personal config decoupling:**
  - `.gitignore` uses `/configs/` (leading slash), `data/`, `logs/`, and `.env`, keeping `templates/configs/` versioned in Git while local `/configs/` remains completely untracked.
  - Running `./scripts/run.sh` on a clean clone auto-bootstraps a valid empty `configs/notifier.json` (`sources: []`, `channels: []`, `routes: []`) and runs cleanly without crashing.
  - `./scripts/init_config.sh` supports `--with-demo` (non-destructive and strictly idempotent even on an existing `configs/notifier.json`), `--copy-examples`, and `--force`.
- **Strict configuration validation (`ConfigError`):** Unknown JSON keys are rejected immediately; booleans are never coerced into `int`/`float`; URLs, positive intervals/timeouts, unique IDs, secret-source invariants, and cross-references (`routes` referencing declared `sources` and `channels`) are verified at load time.
- **Secret hygiene:** Never commit real webhook URLs or tokens. Sources load auth tokens strictly from environment variables (`auth_token_env`), while `discord_webhook` channels support environment variables (`webhook_url_env`, recommended) or direct `webhook_url` strictly inside gitignored `/configs/`. Secrets and webhook tokens are always masked in logs and error messages.

---

## 2. Three-Layer Declarative Architecture

```text
[ SOURCES ]                   [ CORE: Event / Router / Formatter / State ]      [ CHANNELS ]
configs/sources/*.json   -->   NormalizedEvent (100% domain-agnostic)      -->  configs/channels/*.json
 - http_json_poller             - declarative dot-path extraction & formats     - discord_webhook (v1)
 - http_webhook_receiver        - generic route filters (source/group/tag/val)  - console (debug/demo)
 - synthetic (demo offline)     - atomic cursor & dedup in data/state.json      - CHANNEL_REGISTRY plugin API
                                - optional generic post-delivery HTTP ack
```

### Layer 1 — Sources (`SOURCE_REGISTRY`)
1. **`http_json_poller`:** Periodic pull from any HTTP/HTTPS JSON endpoint with query params, headers, env-based auth, optional incremental `cursor_param`, declarative `event_mapping`, `skip_existing_on_first_run`, optional `max_event_age_sec`, and optional post-delivery HTTP `ack` callback.
2. **`http_webhook_receiver`:** Embedded `ThreadingHTTPServer` (`server.{enabled, host, port, max_body_bytes}`) accepting `POST /hooks/{source_id}` JSON payloads with optional secret header validation and `GET /health`, sharing the exact same `event_mapping`.
3. **`synthetic`:** Deterministic offline event generator for `--with-demo`, formatting checks, and offline testing.

### Layer 2 — Core (`NormalizedEvent`, `Router`, `StateStore`, `NotifierRunner`)
- **Declarative mapping (`mapping.py`):** Dot-path extraction across nested dicts, list indices, and embedded JSON-encoded strings; safe `{dot.path}` template rendering; built-in formatters (`raw`, `percent`, `signed_percent`, `percent_100`, `signed_percent_100`, `float2`, `float4`, `int`, `iso_utc`); null/missing field omission; hex color maps.
- **Routing (`router.py`):** Matches `source_id`, glob `group_keys`, glob `tags`, and generic `filters` (`==`, `!=`, `>`, `>=`, `<`, `<=`, `in`, `not_in`, `contains`) against `event.raw`, with optional per-route `mention` and per-channel delivery deduplication for each event.
- **Atomic state (`state.py`):** Persists per-source `initialized`, `last_cursor`, and bounded `sent_ids` (default 2,000) in `data/state.json` via temporary file + `os.fsync` + `os.replace`.
- **24/7 resilience (`runtime/runner.py`):** Isolates transient external API errors, only runs `ack` after 100% of matched target channels succeed, and shuts down cleanly on `SIGINT`/`SIGTERM` after flushing state.

### Layer 3 — Channels (`CHANNEL_REGISTRY`)
1. **`discord_webhook`:** Structured Discord Embeds with safe truncation respecting Discord API limits (title <= 256, description <= 4096, field name <= 256, field value <= 1024, max 25 fields, total embed text <= 6000), optional `content` for role/user mentions, `200`/`204` success handling, `429 Too Many Requests` (`retry_after` / `Retry-After`) handling, and bounded exponential backoff on `5xx`/network failures.
2. **`console`:** Clean human-readable `stdout` formatting for `--with-demo`, development, and `--dry-run`.

---

## 3. Milestone Roadmap

| Release | Status | Scope | Verification Criteria |
| :--- | :--- | :--- | :--- |
| **`v0.1.0`** | Completed | Repo setup, `.gitignore`, `pyproject.toml`, `docs/00`–`01`, `templates/configs/`, core `models.py`, `security.py`, `mapping.py`, `router.py`, `state.py`, strict `config.py` + auto-bootstrap & idempotent demo init. | Unit tests validating all `templates/configs/` files, strict schema/unknown-key/bool rejection, bootstrap & `--with-demo` idempotency, dot-paths/embedded JSON/formatters, route filtering/dedup, and atomic `StateStore`. |
| **`v0.2.0`** | Completed | `CHANNEL_REGISTRY`, `console` channel, `discord_webhook` channel (Embed builder, strict limit truncation, `200`/`204`/`429`/`5xx` retry & backoff, URL masking). | Unit and local mock HTTP server tests for Discord Embed limits, rate-limit `retry_after`, `5xx` retries, error masking, and console output. |
| **`v0.3.0`** | Completed | `SOURCE_REGISTRY`, `synthetic` source, `http_json_poller` (cursor, `skip_existing_on_first_run`, `max_event_age_sec`, generic `ack`), and `http_webhook_receiver` (`ThreadingHTTPServer`, `POST /hooks/{source_id}`, auth, `GET /health`). | Unit and mock HTTP server integration tests for polling, cursor progression, first-run skip, age filtering, `ack`, webhook auth/validation, and synthetic determinism. |
| **`v1.0.0`** | Completed | `NotifierRunner` (24/7 loop, signal handling, dry-run, test-send, strict post-delivery `ack`), CLIs (`apps/init_config_app.py`, `apps/notifier_app.py`, `scripts/init_config.sh`, `scripts/run.sh`), complete `docs/` & `README.md`, full offline E2E test suite. | End-to-end mock pipeline tests (REST poller + Discord `204`/`429`/`500` + failed-delivery no-ack retry, inbound webhook -> Discord, clean-dir auto-bootstrap, CLI flags, domain-agnostic core verification). |
| **`v1.0.1`** | Completed | Production hardening: `--once` skips starting `WebhookServer`, lock-free network I/O & `SIGTERM`-interruptible retry sleeps, bounded `5xx` exponential backoff, socket read timeout & sanitized HTTP 500 in `WebhookServer`, optional `order` (`asc` \| `desc`) in `http_json_poller`, out-of-range timestamp & malformed URL/filter guards, true UTC log timestamps, docs/CLI parity, and expanded regression tests. | Regression tests for partial multi-channel failure, unmatched/failed-ack handling, webhook HTTP errors, `--once` port safety, descending poller order, out-of-range timestamps, malformed URLs, corrupt state handling, and CLI exit codes (`./scripts/test.sh`). |
