# Architecture & Event Pipeline

This document describes the three-layer architecture of **NotifierBot**, its plugin registries (`SOURCE_REGISTRY` and `CHANNEL_REGISTRY`), delivery/acknowledgment guarantees, atomic state management, and extension points.

---

## 1. Three-Layer Pipeline

```text
+---------------------------+     +------------------------------------------+     +---------------------------+
| LAYER 1: SOURCES          |     | LAYER 2: CORE                            |     | LAYER 3: CHANNELS         |
| SOURCE_REGISTRY           |     |                                          |     | CHANNEL_REGISTRY          |
|                           |     |  NormalizedEvent (100% domain-agnostic)  |     |                           |
| - http_json_poller        | --> |  - mapping.py (dot-paths + formatters)   | --> | - discord_webhook         |
| - http_webhook_receiver   |     |  - router.py  (glob/filter + ch dedup)   |     | - console                 |
| - synthetic               |     |  - state.py   (atomic data/state.json)   |     | - custom plugins          |
| - custom plugins          |     |  - runner.py  (24/7 loop + post-ack)     |     |                           |
+---------------------------+     +------------------------------------------+     +---------------------------+
```

The entire `src/notifierbot/` package uses **Python 3.11+ standard library only** and contains **zero domain-specific logic**. Every domain concept (titles, tags, colors, fields, grouping keys, filters, endpoints) is expressed declaratively in JSON files under gitignored `/configs/`.

---

## 2. Layer 1 — Sources (`src/notifierbot/sources/`)

Every source inherits from `BaseSource` and registers into `SOURCE_REGISTRY`:

### `http_json_poller`
- Polls any HTTP/HTTPS JSON endpoint (`GET` or `POST`, empty body on `POST`) on `poll_interval_sec`.
- Supports static `query_params`, optional incremental `cursor_param`, item ordering (`"order": "asc" | "desc"`, reversing `"desc"` responses into chronological oldest-first order before prefix-safe cursor processing), static `headers`, and environment-backed auth (`auth_header` + `auth_token_env` + `auth_scheme`, default `"Bearer"`).
- Extracts items via `event_mapping.items_path` (list or single object) and maps nested dot-paths (including embedded JSON-encoded strings) into `NormalizedEvent`.
- **Anti-flood protection:**
  - `skip_existing_on_first_run` (default `true`): on the very first poll for a source (before `initialized: true` is persisted in `data/state.json`), records existing event IDs and advances the cursor without sending notifications or calling `ack`. Even if the first poll returns 0 events, `initialized` is marked `true` so the first real subsequent event is delivered immediately.
  - `max_event_age_sec`: drops stale events older than the configured threshold while recording their IDs so they are not re-evaluated.
- **Optional generic HTTP `ack`:** executes `ack.method` (`GET|POST|PUT|PATCH|DELETE`, empty body on `POST|PUT|PATCH`) against rendered `ack.url_template` strictly after 100% of matching enabled channels confirm delivery. Unmatched events (0 matching enabled channels) are recorded in `StateStore` and do **not** trigger `ack`.

### `http_webhook_receiver`
- Push-based source served by the embedded `WebhookServer` (`ThreadingHTTPServer` with a 10s socket read timeout per connection) when `server.enabled` is `true` (not started when running `--once`).
- Exposes:
  - `GET /health` -> `200 OK` JSON with version and active webhook source IDs.
  - `POST /hooks/{source_id}` -> validates optional secret header (`auth_scheme` defaults to `""`) with constant-time `hmac.compare_digest`, enforces `server.max_body_bytes` (`413` on overflow), maps single-object or array JSON payloads using the exact same `event_mapping` (auto-generating an event ID if `id_path` is omitted/absent), routes and delivers immediately without holding global state locks during network I/O, and returns JSON delivery counts (`200` on success, `502` on delivery failure, sanitized `500` on unexpected errors).

### `synthetic`
- Deterministic offline generator seeded by `seed`, advancing smoothly across restarts via `StateStore`. Used by `--with-demo`, formatting experiments, and offline testing.

---

## 3. Layer 2 — Core Engine

### Declarative Mapping (`src/notifierbot/mapping.py`)
- `extract_dot_path()` traverses nested objects, list indices (`items.0.name`), and transparently parses JSON-encoded string fields when deeper path segments remain (e.g., `payload_json.reason`).
- `render_template()` evaluates `{dot.path}` placeholders safely against raw payloads and built-in event metadata (`source_id`, `event_id`, `group_key`, `tag`, `timestamp_utc`), escaping literal braces via `{{` / `}}`.
- Missing or `null` field values (or non-numeric values on numeric formats) are omitted cleanly rather than crashing delivery.

### Router (`src/notifierbot/router.py`)
- Evaluates enabled routes against `source_id`, glob patterns (`fnmatch`) on `group_keys` and `tags`, and generic raw-payload `filters` (`==`, `!=`, `>`, `>=`, `<`, `<=`, `in`, `not_in`, `contains`), never coercing booleans into numbers.
- Deduplicates matching routes per `channel_id`: if two routes match the same event and target the same channel, that channel receives exactly one notification (merging distinct non-empty `mention` strings cleanly).

### Delivery, Prefix-Safe Cursors & Atomic State (`src/notifierbot/state.py`, `src/notifierbot/runtime/runner.py`)
- `StateStore` persists per-source `initialized`, `last_cursor`, and a bounded FIFO set of `sent_ids` (default 2,000) to `data/state.json` via temporary file in the same directory + `os.fsync` + `os.replace`.
- **At-least-once delivery with deduplication:**
  - If any target channel fails for an event, `ack` is **not** called, the event is **not** marked in `sent_ids`, and `last_cursor` does **not** advance past that failed event (prefix-safe cursor).
  - If a multi-channel event succeeds on Channel A and fails on Channel B, an in-memory partial-delivery tracker skips Channel A on retry and only retries Channel B; once Channel B succeeds, `ack` runs and the event is persisted in `StateStore`.
- **Resilience & graceful shutdown:**
  - Transient source errors are caught per source and retried after `runtime.error_backoff_sec` without terminating the daemon or blocking other sources.
  - `SIGINT` and `SIGTERM` finish in-flight deliveries, stop the webhook server cleanly, and flush `StateStore` before exiting.

---

## 4. Layer 3 — Channels (`src/notifierbot/channels/`)

### `discord_webhook`
- Builds structured Discord Embeds (`title`, `description`, `color`, `url`, `fields`, `footer`, `timestamp`) and optional `content` for role/user mentions.
- Strictly enforces Discord API limits: `content <= 2000`, `title <= 256`, `description <= 4096`, `field.name <= 256`, `field.value <= 1024`, max `25` fields, `footer <= 2048`, and combined embed text `<= 6000` characters.
- Handles `200`/`204` success, `429 Too Many Requests` (respecting JSON `retry_after` or `Retry-After` header clamped by `rate_limit_max_wait_sec`), and bounded exponential backoff (`min(retry_backoff_sec * 2^(attempt-1), rate_limit_max_wait_sec)`) on `5xx` and transient network errors, waking immediately if `SIGINT`/`SIGTERM` is received.
- Masks webhook URL tokens (`/webhooks/<id>/**REDACTED**`) and secrets in all logs and error strings (`src/notifierbot/security.py`).

### `console`
- Formats normalized notifications cleanly to `stdout` for demos, local development, and `--dry-run`.

---

## 5. Extending NotifierBot (Custom Channels & Sources)

To add a new channel (e.g., Telegram, Slack, SMTP) without changing routing, mapping, or sources:
1. Subclass `BaseChannel` in `src/notifierbot/channels/<name>.py` implementing `send(event, *, mention="", dry_run=False) -> DeliveryResult`.
2. Add its typed dataclass and strict validator branch in `src/notifierbot/config.py`.
3. Register it via `register_channel("<type>", MyChannel)` in `src/notifierbot/channels/__init__.py`.

The exact same pattern applies to new event sources via `BaseSource` and `register_source("<type>", MySource)`.
