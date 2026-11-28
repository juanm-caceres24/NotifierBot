"""End-to-end integration tests for NotifierRunner with mock REST API, webhook receiver, and Discord server."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from notifierbot.config import default_templates_dir, load_config_dict
from notifierbot.runtime import NotifierRunner


class _MockAlertApiServer:
    """Simulates a companion alerts REST API (/api/alerts + /api/alerts/{id}/ack)."""

    def __init__(self) -> None:
        self.alerts: list[dict[str, Any]] = []
        self.acked_ids: list[str] = []
        self.fail_get = False
        self._lock = threading.Lock()
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def _send(self, code: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                with owner._lock:
                    if owner.fail_get:
                        self._send(503, {"error": "down"})
                        return
                    parsed = urlsplit(self.path)
                    qs = parse_qs(parsed.query)
                    since = int(qs["since_id"][0]) if "since_id" in qs else 0
                    items = [a for a in owner.alerts if int(a["id"]) > since]
                self._send(200, {"alerts": items})

            def do_POST(self) -> None:  # noqa: N802
                parts = [p for p in urlsplit(self.path).path.split("/") if p]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "alerts" and parts[3] == "ack":
                    with owner._lock:
                        owner.acked_ids.append(parts[2])
                    self._send(200, {"ok": True, "id": parts[2]})
                    return
                self._send(404, {"error": "not found"})

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> _MockAlertApiServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


class _MockDiscordWebhookServer:
    """Simulates a Discord incoming webhook endpoint with programmable status responses."""

    def __init__(self) -> None:
        self.responses: list[tuple[int, dict[str, str], str]] = []
        self.deliveries: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8")) if raw else None
                with owner._lock:
                    owner.deliveries.append({"path": self.path, "body": body})
                    if owner.responses:
                        code, hdrs, text = owner.responses.pop(0)
                    else:
                        code, hdrs, text = 204, {}, ""
                self.send_response(code)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                encoded = text.encode("utf-8")
                if encoded:
                    self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                if encoded:
                    self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def webhook_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/webhooks/777/SecretE2EToken"

    def __enter__(self) -> _MockDiscordWebhookServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


class TestRunnerEndToEnd(unittest.TestCase):
    def test_poller_to_discord_e2e_no_ack_on_failure_then_429_retry_and_restart_dedup(self) -> None:
        now_ms = 1735693200000
        tb_template = json.loads(
            (default_templates_dir() / "sources" / "example_tradingbot_alerts.json").read_text(
                encoding="utf-8"
            )
        )
        with _MockAlertApiServer() as api, _MockDiscordWebhookServer() as discord:
            # Pre-existing backlog alert should be suppressed on first run
            api.alerts.append(
                {
                    "id": 1,
                    "asset_id": "btc_1h",
                    "symbol": "BTCUSDT",
                    "timeframe": "1h",
                    "created_at_ms": now_ms - 10_000,
                    "action": "LONG",
                    "confidence": 0.70,
                    "consecutive_hits": 2,
                    "payload": {
                        "expected_move_pct": 0.02,
                        "estimated_tp": 100000.0,
                        "estimated_sl": 97000.0,
                        "risk_reward": 2.0,
                        "signal": {"long": 0.70, "hold": 0.20, "short": 0.10},
                        "reason": "Backlog alert",
                    },
                }
            )

            with tempfile.TemporaryDirectory() as tmp:
                state_path = str(Path(tmp) / "state.json")
                src_cfg = dict(tb_template)
                src_cfg["url"] = f"{api.base_url}/api/alerts"
                src_cfg["ack"] = dict(tb_template["ack"])
                src_cfg["ack"]["enabled"] = True
                src_cfg["ack"]["url_template"] = f"{api.base_url}/api/alerts/{{id}}/ack"

                raw_cfg = {
                    "runtime": {
                        "state_path": state_path,
                        "max_sent_ids_per_source": 500,
                        "log_level": "INFO",
                        "error_backoff_sec": 1.0,
                    },
                    "server": {"enabled": False, "host": "127.0.0.1", "port": 0, "max_body_bytes": 65536},
                    "sources": [src_cfg],
                    "channels": [
                        {
                            "id": "discord_btc_1h",
                            "type": "discord_webhook",
                            "enabled": True,
                            "webhook_url": discord.webhook_url,
                            "webhook_url_env": "",
                            "max_retries": 1,
                            "retry_backoff_sec": 0.1,
                            "rate_limit_max_wait_sec": 5.0,
                        }
                    ],
                    "routes": [
                        {
                            "id": "btc_1h_route",
                            "enabled": True,
                            "source_id": "tradingbot_alerts",
                            "group_keys": ["btc_1h"],
                            "tags": ["LONG", "SHORT"],
                            "filters": [{"path": "confidence", "op": ">=", "value": 0.5}],
                            "channel_ids": ["discord_btc_1h"],
                            "mention": "<@&555>",
                        }
                    ],
                }
                cfg = load_config_dict(raw_cfg)
                sleeps: list[float] = []
                runner = NotifierRunner(
                    cfg,
                    channel_kwargs={"discord_btc_1h": {"sleep_fn": sleeps.append}},
                    now_ms_fn=lambda: now_ms,
                )

                # Cycle 1: first run suppresses backlog alert #1 (no Discord post, no ack)
                s1 = runner.poll_once()
                self.assertEqual(s1.skipped_initial, 1)
                self.assertEqual(len(discord.deliveries), 0)
                self.assertEqual(api.acked_ids, [])
                self.assertEqual(runner.state.get_cursor("tradingbot_alerts"), "1")

                # Alert #2 arrives; Discord returns 500 on all attempts -> MUST NOT ack or mark sent
                api.alerts.append(
                    {
                        "id": 2,
                        "asset_id": "btc_1h",
                        "symbol": "BTCUSDT",
                        "timeframe": "1h",
                        "created_at_ms": now_ms - 1000,
                        "action": "LONG",
                        "confidence": 0.68,
                        "consecutive_hits": 2,
                        "payload": {
                            "expected_move_pct": 0.025,
                            "estimated_tp": 102500.0,
                            "estimated_sl": 98500.0,
                            "risk_reward": 2.4,
                            "signal": {"long": 0.68, "hold": 0.22, "short": 0.10},
                            "reason": "Momentum breakout",
                        },
                    }
                )
                discord.responses = [(500, {}, "upstream down"), (500, {}, "still down")]
                with self.assertLogs("notifierbot", level="WARNING"):
                    s2 = runner.poll_once()
                self.assertEqual(s2.deliveries_failed, 1)
                self.assertEqual(s2.acks_ok, 0)
                self.assertEqual(api.acked_ids, [])
                self.assertFalse(runner.state.has_sent("tradingbot_alerts", "2"))
                self.assertEqual(runner.state.get_cursor("tradingbot_alerts"), "1")

                # Cycle 3: Discord returns 429 (retry_after=0.25) then 204 -> delivers AND acks!
                discord.responses = [
                    (429, {"Content-Type": "application/json"}, json.dumps({"retry_after": 0.25})),
                    (204, {}, ""),
                ]
                with self.assertLogs("notifierbot.channels.discord", level="WARNING"):
                    s3 = runner.poll_once()
                self.assertEqual(s3.deliveries_ok, 1)
                self.assertEqual(s3.deliveries_failed, 0)
                self.assertEqual(s3.acks_ok, 1)
                self.assertIn(0.25, sleeps)
                self.assertEqual(api.acked_ids, ["2"])
                self.assertTrue(runner.state.has_sent("tradingbot_alerts", "2"))
                self.assertEqual(runner.state.get_cursor("tradingbot_alerts"), "2")

                last_embed = discord.deliveries[-1]["body"]["embeds"][0]
                self.assertEqual(discord.deliveries[-1]["body"]["content"], "<@&555>")
                self.assertEqual(last_embed["title"], "BTCUSDT (1h) — LONG")
                self.assertEqual(last_embed["description"], "Momentum breakout")
                fields = {f["name"]: f["value"] for f in last_embed["fields"]}
                self.assertEqual(fields["Confidence"], "68.0%")
                self.assertEqual(fields["Expected Move"], "+2.50%")

                # Restart with a fresh NotifierRunner loading persisted state.json -> zero duplicates
                restarted = NotifierRunner(
                    cfg,
                    channel_kwargs={"discord_btc_1h": {"sleep_fn": sleeps.append}},
                    now_ms_fn=lambda: now_ms + 5000,
                )
                prev_count = len(discord.deliveries)
                s4 = restarted.poll_once()
                self.assertEqual(s4.events_processed, 0)
                self.assertEqual(len(discord.deliveries), prev_count)

                # External API goes down -> runner catches SourceError and stays alive
                api.fail_get = True
                with self.assertLogs("notifierbot.runtime", level="ERROR"):
                    s5 = restarted.poll_once()
                self.assertEqual(s5.source_errors, 1)

    def test_prefix_safe_cursor_when_first_item_fails_and_second_succeeds(self) -> None:
        now_ms = 1735693200000
        with _MockAlertApiServer() as api, _MockDiscordWebhookServer() as discord:
            api.alerts = [
                {
                    "id": 10,
                    "asset_id": "svc_a",
                    "symbol": "A",
                    "timeframe": "1h",
                    "created_at_ms": now_ms,
                    "action": "ERROR",
                    "confidence": 0.9,
                    "payload": {"reason": "First fails"},
                },
                {
                    "id": 11,
                    "asset_id": "svc_a",
                    "symbol": "B",
                    "timeframe": "1h",
                    "created_at_ms": now_ms,
                    "action": "ERROR",
                    "confidence": 0.9,
                    "payload": {"reason": "Second succeeds"},
                },
            ]
            with tempfile.TemporaryDirectory() as tmp:
                cfg = load_config_dict(
                    {
                        "runtime": {"state_path": str(Path(tmp) / "state.json")},
                        "server": {"enabled": False},
                        "sources": [
                            {
                                "id": "poller",
                                "type": "http_json_poller",
                                "url": f"{api.base_url}/api/alerts",
                                "cursor_param": "since_id",
                                "skip_existing_on_first_run": False,
                                "event_mapping": {
                                    "items_path": "alerts",
                                    "id_path": "id",
                                    "group_path": "asset_id",
                                    "tag_path": "action",
                                    "title_template": "{symbol}",
                                    "summary_template": "{payload.reason}",
                                },
                            }
                        ],
                        "channels": [
                            {
                                "id": "dc",
                                "type": "discord_webhook",
                                "webhook_url": discord.webhook_url,
                                "webhook_url_env": "",
                                "max_retries": 0,
                            }
                        ],
                        "routes": [
                            {
                                "id": "r1",
                                "source_id": "poller",
                                "channel_ids": ["dc"],
                            }
                        ],
                    }
                )
                runner = NotifierRunner(cfg, now_ms_fn=lambda: now_ms)

                # Event 10 gets 500, Event 11 gets 204
                discord.responses = [(500, {}, "fail 10"), (204, {}, "")]
                with self.assertLogs("notifierbot", level="ERROR"):
                    s1 = runner.poll_once()
                self.assertEqual(s1.deliveries_failed, 1)
                self.assertEqual(s1.deliveries_ok, 1)
                self.assertFalse(runner.state.has_sent("poller", "10"))
                self.assertTrue(runner.state.has_sent("poller", "11"))
                # Cursor must NOT advance past failed event 10
                self.assertEqual(runner.state.get_cursor("poller"), "")

                # Next poll retries ONLY 10 (skips 11 as duplicate) and advances cursor to 11
                discord.responses = [(204, {}, "")]
                s2 = runner.poll_once()
                self.assertEqual(s2.deliveries_ok, 1)
                self.assertEqual(s2.skipped_duplicate, 1)
                self.assertTrue(runner.state.has_sent("poller", "10"))
                self.assertEqual(runner.state.get_cursor("poller"), "11")

    def test_inbound_webhook_push_to_discord_and_dedup(self) -> None:
        with _MockDiscordWebhookServer() as discord, tempfile.TemporaryDirectory() as tmp:
            cfg = load_config_dict(
                {
                    "runtime": {"state_path": str(Path(tmp) / "state.json")},
                    "server": {"enabled": True, "host": "127.0.0.1", "port": 0, "max_body_bytes": 65536},
                    "sources": [
                        {
                            "id": "server_hooks",
                            "type": "http_webhook_receiver",
                            "auth_header": "X-Secret",
                            "auth_token_env": "E2E_HOOK_SECRET",
                            "auth_scheme": "",
                            "event_mapping": {
                                "items_path": "",
                                "id_path": "id",
                                "group_path": "service",
                                "tag_path": "level",
                                "title_template": "[{level}] {service} — {title}",
                                "summary_template": "{message}",
                                "color_map": {"OK": "#22C55E", "ERROR": "#EF4444"},
                            },
                        }
                    ],
                    "channels": [
                        {
                            "id": "dc_ops",
                            "type": "discord_webhook",
                            "webhook_url": discord.webhook_url,
                            "webhook_url_env": "",
                            "max_retries": 0,
                        }
                    ],
                    "routes": [
                        {
                            "id": "ops_route",
                            "source_id": "server_hooks",
                            "channel_ids": ["dc_ops"],
                        }
                    ],
                }
            )
            runner = NotifierRunner(cfg)
            with patch.dict(os.environ, {"E2E_HOOK_SECRET": "hook-secret-123"}, clear=False):
                srv = runner.start_webhook_server()
                assert srv is not None
                try:
                    url = f"http://127.0.0.1:{srv.bound_port}/hooks/server_hooks"
                    payload = json.dumps(
                        {
                            "id": "job-42",
                            "service": "backup",
                            "level": "OK",
                            "title": "Backup finished",
                            "message": "Uploaded cleanly",
                        }
                    ).encode("utf-8")
                    req = urllib.request.Request(
                        url,
                        data=payload,
                        method="POST",
                        headers={"Content-Type": "application/json", "X-Secret": "hook-secret-123"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(body["delivered"], 1)
                        self.assertEqual(body["skipped_duplicate"], 0)

                    self.assertEqual(len(discord.deliveries), 1)
                    self.assertEqual(
                        discord.deliveries[0]["body"]["embeds"][0]["title"],
                        "[OK] backup — Backup finished",
                    )

                    # Duplicate webhook with same id="job-42" must be deduplicated
                    req2 = urllib.request.Request(
                        url,
                        data=payload,
                        method="POST",
                        headers={"Content-Type": "application/json", "X-Secret": "hook-secret-123"},
                    )
                    with urllib.request.urlopen(req2, timeout=5) as resp2:
                        body2 = json.loads(resp2.read().decode("utf-8"))
                        self.assertEqual(body2["delivered"], 0)
                        self.assertEqual(body2["skipped_duplicate"], 1)
                    self.assertEqual(len(discord.deliveries), 1)
                finally:
                    runner.stop_webhook_server()

    def test_send_test_notification_works_with_zero_sources_and_routes(self) -> None:
        with _MockDiscordWebhookServer() as discord, tempfile.TemporaryDirectory() as tmp:
            cfg = load_config_dict(
                {
                    "runtime": {"state_path": str(Path(tmp) / "state.json")},
                    "server": {"enabled": False},
                    "sources": [],
                    "channels": [
                        {
                            "id": "dc_test",
                            "type": "discord_webhook",
                            "webhook_url": discord.webhook_url,
                            "webhook_url_env": "",
                        }
                    ],
                    "routes": [],
                }
            )
            runner = NotifierRunner(cfg)
            results = runner.send_test_notification()
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].ok)
            self.assertEqual(len(discord.deliveries), 1)
            self.assertIn("Test Notification", discord.deliveries[0]["body"]["embeds"][0]["title"])


if __name__ == "__main__":
    unittest.main()
