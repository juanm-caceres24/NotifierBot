# Configuration & Templates Reference

NotifierBot keeps its versioned core cleanly separated from your personal configuration and secrets:
- **`templates/configs/`** (tracked in Git): minimal, generic, secret-free starter templates.
- **`/configs/`** (gitignored via leading slash alongside `data/`, `logs/`, and `.env`): your local production configurations, Discord channels, API endpoints, and routing rules.

All configuration files are strictly validated by `src/notifierbot/config.py`: **unknown keys raise `ConfigError` immediately**, booleans are never accepted for integer/float fields, and cross-references (`routes` -> `sources`/`channels`) are verified at load time.

---

## 1. Initialization & Auto-Bootstrap

### Clean Clone Auto-Bootstrap
Running `./scripts/run.sh` on a fresh clone with no `/configs/` automatically creates a minimal empty `configs/notifier.json` (`sources: []`, `channels: []`, `routes: []`) and starts cleanly without crashing.

### Explicit Initialization (`./scripts/init_config.sh`)
```bash
# Minimal setup (creates configs/notifier.json + configs/channels/console.json if missing)
./scripts/init_config.sh

# Register offline demo (safe & idempotent even on an existing configs/notifier.json)
./scripts/init_config.sh --with-demo

# Copy all reference templates (Discord, HTTP poller, webhook receiver, TradingBot alerts)
./scripts/init_config.sh --copy-examples

# Reset existing files back to clean template defaults
./scripts/init_config.sh --force

# Custom target config path / quiet mode
./scripts/init_config.sh --config configs/custom.json --quiet
```

### Runtime CLI Flags (`./scripts/run.sh [config]`)
| Argument / Flag | Default | Purpose |
| :--- | :--- | :--- |
| `[config]` | `configs/notifier.json` | Optional positional path to root JSON config (auto-bootstraps minimal file only for `configs/notifier.json`) |
| `--dry-run` | `false` | Format and route events without sending outbound network requests or mutating `data/state.json` |
| `--test-send` | `false` | Send one diagnostic test notification directly to every enabled channel and exit (`1` if any channel fails) |
| `--once` | `false` | Poll all enabled pull sources once and exit cleanly (does not start the embedded `WebhookServer`) |
| `--max-cycles <N>` | `None` | Stop cleanly after completing `N` (`>= 1`) poll cycles |
| `--quiet` | `false` | Suppress `INFO` logs (`WARNING` and `ERROR` only) |
| `--log-level <LEVEL>` | Config value | Override `runtime.log_level` (`DEBUG\|INFO\|WARNING\|ERROR\|CRITICAL`) |
| `--version` | — | Print `NotifierBot <version>` and exit |

---

## 2. Root Configuration (`configs/notifier.json`)

Template: `templates/configs/notifier.json`

| Section / Key | Type | Default / Allowed | Purpose |
| :--- | :--- | :--- | :--- |
| `runtime.state_path` | `str` | `"data/state.json"` | Atomic cursor & deduplication state file |
| `runtime.max_sent_ids_per_source` | `int` | `2000` (`>= 1`) | Maximum event IDs retained per source for deduplication |
| `runtime.log_level` | `str` | `"INFO"` (`DEBUG\|INFO\|WARNING\|ERROR\|CRITICAL`) | Default logging verbosity |
| `runtime.error_backoff_sec` | `float` | `5.0` (`> 0`) | Delay before retrying a source after a poll error |
| `server.enabled` | `bool` | `false` | Enables the embedded HTTP webhook receiver (`ThreadingHTTPServer`) |
| `server.host` | `str` | `"127.0.0.1"` | Bind address (`127.0.0.1` for local scripts/apps, or LAN/Tailscale IP) |
| `server.port` | `int` | `8090` (`0..65535`) | Listening port (`0` selects an ephemeral OS port) |
| `server.max_body_bytes` | `int` | `1048576` (`>= 1024`) | Maximum allowed inbound webhook JSON body size |
| `sources` | `list` | Required (may be `[]`) | Inline source objects or `{"config_path": "sources/<file>.json", ...}` with optional nested overrides |
| `channels` | `list` | Required (may be `[]`) | Inline channel objects or `{"config_path": "channels/<file>.json", ...}` with optional nested overrides |
| `routes` | `list` | Required (may be `[]`) | Declarative routing rules linking `source_id` to `channel_ids` |

### Route Rule Schema (`routes[]`)

| Key | Type | Default / Allowed | Purpose |
| :--- | :--- | :--- | :--- |
| `id` | `str` | Required (`[A-Za-z0-9_-]+`, unique) | Route identifier for logging and idempotent updates |
| `enabled` | `bool` | `true` | Enable/disable the route without removing it |
| `source_id` | `str` | Required | Must match an existing `id` in `sources` |
| `group_keys` | `list[str]` | `["*"]` | Exact values or glob patterns (`"btc_*"`, `"*"`) matched against `event.group_key` |
| `tags` | `list[str]` | `["*"]` | Exact values or glob patterns (`"LONG"`, `"ERROR"`, `"*"`) matched against `event.tag` |
| `filters` | `list[dict]` | `[]` | List of `{"path": "<dot.path>", "op": "<op>", "value": <val>}` evaluated against `event.raw` |
| `channel_ids` | `list[str]` | Required (non-empty, unique) | Target channel IDs (each must exist in `channels`) |
| `mention` | `str` | `""` | Optional mention prefix (e.g., `"<@&ROLE_ID>"` or `"<@USER_ID>"`) |

Supported filter operators (`filters[].op`):
- Equality: `"=="`, `"!="` (strict type safety: `true != 1`)
- Numeric comparisons: `">"`, `">="`, `"<"`, `"<="` (rejects booleans; requires finite numbers)
- Membership / substring: `"in"`, `"not_in"` (requires list `value`), `"contains"` (substring on string, element in list, or hashable key in object)

> **Fail-closed & unmatched semantics:** If a filter `path` is missing from `event.raw`, the filter evaluates to `false` (including for `!=` and `not_in`). Events matching zero enabled channels are marked in `StateStore` to avoid re-polling and do **not** trigger source `ack` callbacks.

---

## 3. Channel Schemas (`configs/channels/*.json`)

### `console` (`templates/configs/channels/console.json`)
| Key | Type | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `id`, `type`, `enabled` | `str`, `"console"`, `bool` | — | Channel identity and toggle |
| `show_fields` | `bool` | `true` | Print normalized fields below title/summary |
| `include_raw` | `bool` | `false` | Print compact raw JSON payload |

### `discord_webhook` (`templates/configs/channels/discord_example.json`)
| Key | Type | Default / Rules | Purpose |
| :--- | :--- | :--- | :--- |
| `id`, `type`, `enabled` | `str`, `"discord_webhook"`, `bool` | — | Channel identity and toggle |
| `webhook_url_env` | `str` | Recommended | Environment variable holding the Discord Webhook URL |
| `webhook_url` | `str` | `""` | Direct webhook URL (use strictly inside gitignored `/configs/`). **Exactly one** of `webhook_url_env` or `webhook_url` must be non-empty |
| `username` | `str` | `"NotifierBot"` | Display username override for the webhook |
| `avatar_url` | `str` | `""` | Optional `http://` or `https://` avatar image URL |
| `timeout_sec` | `float` | `10.0` (`> 0`) | HTTP timeout per attempt |
| `max_retries` | `int` | `3` (`>= 0`) | Retries on `429`, `5xx`, or transient network errors |
| `retry_backoff_sec` | `float` | `1.0` (`> 0`) | Base exponential backoff delay for `5xx`/network retries |
| `rate_limit_max_wait_sec` | `float` | `30.0` (`> 0`) | Upper cap for both Discord `429` `retry_after` waits and `5xx`/network exponential backoff |
| `footer_template` | `str` | `"{source_id} \| {group_key} \| #{event_id}"` | Embed footer template |

---

## 4. Source Schemas (`configs/sources/*.json`)

### Declarative `event_mapping` (Shared by `http_json_poller` & `http_webhook_receiver`)

| Key | Type | Default / Allowed | Purpose |
| :--- | :--- | :--- | :--- |
| `items_path` | `str` | `""` | Dot-path to array or single object (`""` uses root payload) |
| `id_path` | `str` | Required for poller; optional for webhook | Dot-path to unique event ID (auto-generated on webhook if missing) |
| `group_path` / `default_group` | `str` | `""` / `"default"` | Dot-path to logical grouping key (e.g., `"asset_id"`, `"service"`, `"host"`) |
| `tag_path` / `default_tag` | `str` | `""` / `"INFO"` | Dot-path to severity/action tag (e.g., `"action"`, `"severity"`, `"level"`) |
| `timestamp_path` | `str` | `""` | Dot-path to event timestamp (defaults to current UTC time if empty/missing) |
| `timestamp_unit` | `str` | `"iso"` (`"ms" \| "s" \| "iso"`) | Timestamp parsing unit |
| `title_template` | `str` | Required | Title template using `{dot.path}` placeholders |
| `summary_template` | `str` | `""` | Description/summary template |
| `link_url_template` | `str` | `""` | Optional `http(s)://` embed title link template (also accepts a single full placeholder such as `"{url}"`) |
| `color_map` / `default_color` | `dict` / `str` | `{}` / `"#3B82F6"` | Tag -> `#RRGGBB` hex color mapping |
| `fields` | `list[dict]` | `[]` | Ordered list of `{"name", "path", "format", "inline"}` (null/missing omitted cleanly) |

#### Built-In Field Formatters (`event_mapping.fields[].format`)

| Format | Input Example | Rendered Output | Notes |
| :--- | :--- | :--- | :--- |
| `"raw"` | `"eu-01"` / `true` | `"eu-01"` / `"true"` | Stringifies scalars or compact JSON |
| `"percent"` | `0.82` | `"82.0%"` | Multiplies decimal fraction by 100 |
| `"signed_percent"` | `0.025` / `-0.012` | `"+2.50%"` / `"-1.20%"` | Signed fractional percentage (`-0.0` safe) |
| `"percent_100"` | `82.0` | `"82.0%"` | Value already in 0..100 percentage points |
| `"signed_percent_100"` | `2.5` / `-1.2` | `"+2.50%"` / `"-1.20%"` | Signed value already in percentage points |
| `"float2"` | `102345.678` | `"102345.68"` | Fixed 2 decimal places |
| `"float4"` | `0.12345` | `"0.1235"` | Fixed 4 decimal places |
| `"int"` | `3` / `3.6` | `"3"` / `"4"` | Rounded integer (rejects booleans) |
| `"iso_utc"` | `1735689600000` | `"2025-01-01T00:00:00Z"` | Accepts epoch ms, epoch s, or ISO-8601 |

> **Embedded JSON strings:** If any dot-path segment resolves to a JSON-encoded string (such as `"payload_json": "{\"reason\":\"...\"}"`) and further segments remain, NotifierBot parses the JSON string automatically (so `payload_json.reason` works seamlessly).

### `http_json_poller` Keys
- `id`, `type` (`"http_json_poller"`), `enabled`
- `url`, `method` (`"GET" | "POST"`, empty body sent on `POST`), `query_params`, `headers`
- `auth_token_env`, `auth_header`, `auth_scheme` (default `"Bearer"`; `auth_token_env` and `auth_header` must be both set or both empty; sources read tokens strictly from environment variables)
- `poll_interval_sec` (`> 0`), `timeout_sec` (`> 0`)
- `cursor_param`, `cursor_initial`
- `skip_existing_on_first_run` (`bool`, default `true`), `max_event_age_sec` (`int >= 0`, `0` disables)
- `order`: `"asc"` (default, oldest-first) or `"desc"` (newest-first responses are reversed chronologically before cursor/dedup processing)
- `event_mapping` (template placeholders resolve against `event.raw` first, then built-ins `source_id`, `event_id`, `group_key`, `tag`, `timestamp_utc`)
- `ack`: `{"enabled", "method", "url_template", "headers", "auth_token_env", "auth_header", "auth_scheme", "timeout_sec"}`
  - Allowed `method`: `"GET" | "POST" | "PUT" | "PATCH" | "DELETE"` (default `"POST"`, empty body on `POST|PUT|PATCH`), `auth_scheme` default `"Bearer"`.
  - Built-in placeholders for `ack.url_template`: `{id}`, `{event_id}`, `{source_id}`, `{group_key}`, `{tag}` (`event.raw` keys take precedence over built-ins).

### `http_webhook_receiver` Keys
- `id`, `type` (`"http_webhook_receiver"`), `enabled`
- `auth_token_env`, `auth_header`, `auth_scheme` (default `""` for raw secret headers like `X-Hook-Token`)
- `max_event_age_sec` (`int >= 0`)
- `event_mapping`

### `synthetic` Keys
- `id`, `type` (`"synthetic"`), `enabled`, `poll_interval_sec`, `events_per_poll`, `seed`, `groups`, `tags`, `color_map`, `default_color`

---

## 5. Step-by-Step: Creating Webhooks in a Private Discord Server

1. Open Discord and create a private server (or select your existing private monitoring server).
2. Create text channels per topic or alert stream — for example:
   - `#btc-15m`, `#btc-1h`, `#btc-4h`, `#btc-1d`
   - `#server-ops` (backups, cron jobs, disk alerts)
3. For each channel:
   - Click the gear icon (**Edit Channel**) -> **Integrations** -> **Webhooks** -> **New Webhook**.
   - Give it a clear name (e.g., `NotifierBot BTC 1h`) and click **Copy Webhook URL**.
4. Store webhook URLs safely in a local gitignored `.env` file (mode `chmod 600 .env`) — **never commit webhook URLs to Git**:
   ```bash
   cat <<'EOF' > .env
   DISCORD_WEBHOOK_BTC_15M="https://discord.com/api/webhooks/CHANNEL_ID/TOKEN"
   DISCORD_WEBHOOK_BTC_1H="https://discord.com/api/webhooks/CHANNEL_ID/TOKEN"
   DISCORD_WEBHOOK_SERVER_OPS="https://discord.com/api/webhooks/CHANNEL_ID/TOKEN"
   NOTIFIER_HOOK_SECRET="choose-a-strong-random-token"
   EOF
   chmod 600 .env
   ```
5. (Optional) To mention a role on high-priority routes: enable **Developer Mode** in Discord settings, right-click the role -> **Copy Role ID**, and set `"mention": "<@&ROLE_ID>"` on that route.

---

## 6. Real-World Recipe: Connecting `TradingBot v1.0.0` with Per-Timeframe Discord Channels

This setup uses **100% generic JSON** (`templates/configs/sources/example_tradingbot_alerts.json`) with zero domain code inside `src/notifierbot/`:

1. Copy the starter examples into your gitignored `/configs/`:
   ```bash
   ./scripts/init_config.sh --copy-examples
   cp configs/sources/example_tradingbot_alerts.json configs/sources/tradingbot_alerts.json
   ```
   *(By default `ack.enabled` is `false` so alerts remain unread in TradingBot's Web Dashboard while `StateStore` + `since_id` guarantee zero duplicate notifications. Set `"ack": {"enabled": true}` if you prefer automatic acknowledgment after Discord confirms delivery.)*

2. Create one channel config per Discord channel (referencing environment variables):
   - `configs/channels/discord_btc_15m.json`: `"id": "discord_btc_15m"`, `"webhook_url_env": "DISCORD_WEBHOOK_BTC_15M"`
   - `configs/channels/discord_btc_1h.json`: `"id": "discord_btc_1h"`, `"webhook_url_env": "DISCORD_WEBHOOK_BTC_1H"`
   - `configs/channels/discord_server_ops.json`: `"id": "discord_server_ops"`, `"webhook_url_env": "DISCORD_WEBHOOK_SERVER_OPS"`

3. Wire sources, channels, and per-timeframe routes in `configs/notifier.json`:
   ```json
   {
     "runtime": {
       "state_path": "data/state.json",
       "max_sent_ids_per_source": 2000,
       "log_level": "INFO",
       "error_backoff_sec": 5.0
     },
     "server": {
       "enabled": true,
       "host": "127.0.0.1",
       "port": 8090,
       "max_body_bytes": 1048576
     },
     "sources": [
       { "config_path": "sources/tradingbot_alerts.json" },
       { "config_path": "sources/example_webhook_receiver.json", "id": "server_hooks", "auth_header": "X-Hook-Token", "auth_token_env": "NOTIFIER_HOOK_SECRET" }
     ],
     "channels": [
       { "config_path": "channels/discord_btc_15m.json" },
       { "config_path": "channels/discord_btc_1h.json" },
       { "config_path": "channels/discord_server_ops.json" }
     ],
     "routes": [
       {
         "id": "btc_15m_signals",
         "enabled": true,
         "source_id": "tradingbot_alerts",
         "group_keys": ["btc_15m"],
         "tags": ["LONG", "SHORT"],
         "filters": [{ "path": "confidence", "op": ">=", "value": 0.35 }],
         "channel_ids": ["discord_btc_15m"],
         "mention": ""
       },
       {
         "id": "btc_1h_high_conf",
         "enabled": true,
         "source_id": "tradingbot_alerts",
         "group_keys": ["btc_1h"],
         "tags": ["LONG", "SHORT"],
         "filters": [{ "path": "confidence", "op": ">=", "value": 0.45 }],
         "channel_ids": ["discord_btc_1h"],
         "mention": "<@&YOUR_ROLE_ID>"
       },
       {
         "id": "server_ops_hooks",
         "enabled": true,
         "source_id": "server_hooks",
         "group_keys": ["*"],
         "tags": ["*"],
         "filters": [],
         "channel_ids": ["discord_server_ops"],
         "mention": ""
       }
     ]
   }
   ```

4. Test Discord connectivity before running 24/7:
   ```bash
   set -a && source .env && set +a
   ./scripts/run.sh --test-send
   ./scripts/run.sh --dry-run --once
   ```

---

## 7. Pushing Custom Notifications from Bash / Cron Scripts

With `server.enabled: true` and a `http_webhook_receiver` source (e.g., `server_hooks`), any bash script, cron job, or backup task can push real-time notifications:

```bash
curl -fsS -X POST "http://127.0.0.1:8090/hooks/server_hooks" \
  -H "Content-Type: application/json" \
  -H "X-Hook-Token: ${NOTIFIER_HOOK_SECRET}" \
  -d '{
    "service": "nightly-backup",
    "level": "OK",
    "title": "PostgreSQL dump uploaded",
    "message": "Snapshot verified cleanly on remote storage.",
    "host": "debian-srv-01",
    "exit_code": 0,
    "duration_sec": 42.7
  }'
```

Check webhook server health at any time:
```bash
curl -fsS http://127.0.0.1:8090/health
```

---

## 8. Running 24/7 on Headless Debian Linux (`nohup` Start / Stop Helpers)

### Start in Background (`nohup`)
```bash
mkdir -p logs
set -a && [ -f .env ] && source .env && set +a
nohup ./scripts/run.sh configs/notifier.json >> logs/notifierbot.log 2>&1 &
echo $! > logs/notifierbot.pid
echo "NotifierBot started (PID $(cat logs/notifierbot.pid))"
```

### Inspect Logs & Process Status
```bash
ps -p "$(cat logs/notifierbot.pid)" -o pid,etime,cmd
tail -f logs/notifierbot.log
```

### Graceful Stop (`SIGTERM` flushes `data/state.json`, works across SSH sessions)
```bash
if [ -f logs/notifierbot.pid ]; then
  PID="$(cat logs/notifierbot.pid)"
  if kill -0 "${PID}" 2>/dev/null; then
    kill -TERM "${PID}"
    for _ in $(seq 1 30); do
      kill -0 "${PID}" 2>/dev/null || break
      sleep 0.2
    done
  fi
  rm -f logs/notifierbot.pid
  echo "NotifierBot stopped cleanly."
fi
```
