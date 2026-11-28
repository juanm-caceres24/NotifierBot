"""Regression test suite for v1.0.1 production hardening."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from notifierbot import __version__
from notifierbot.channels.discord_webhook import DiscordWebhookChannel
from notifierbot.config import (
    ConfigError,
    DiscordWebhookChannelConfig,
    EventMappingConfig,
    FilterRuleConfig,
    HttpWebhookReceiverSourceConfig,
    ServerConfig,
    SyntheticSourceConfig,
    load_config_dict,
)
from notifierbot.mapping import (
    MappingError,
    format_value,
    map_raw_item_to_event,
    parse_timestamp,
)
from notifierbot.models import NormalizedEvent
from notifierbot.router import evaluate_filter
from notifierbot.runtime import NotifierRunner
from notifierbot.sources import (
    HttpWebhookReceiverSource,
    SyntheticSource,
    WebhookDispatchSummary,
    WebhookServer,
)
from notifierbot.state import StateStore

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"


class _ProgrammableRestApi:
    """Mock REST API supporting custom item order and programmable ack HTTP status."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.acked_ids: list[str] = []
        self.ack_status: int = 200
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
                    qs = parse_qs(urlsplit(self.path).query)
                    since = int(qs["since_id"][0]) if "since_id" in qs else 0
                    filtered = [it for it in owner.items if int(it["id"]) > since]
                self._send(200, {"events": filtered})

            def do_POST(self) -> None:  # noqa: N802
                parts = [p for p in urlsplit(self.path).path.split("/") if p]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "events" and parts[3] == "ack":
                    with owner._lock:
                        status = owner.ack_status
                        if 200 <= status < 300:
                            owner.acked_ids.append(parts[2])
                    self._send(status, {"id": parts[2]})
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

    def __enter__(self) -> _ProgrammableRestApi:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


class _ProgrammableWebhookTarget:
    """Mock Discord webhook receiver with optional artificial delay per POST."""

    def __init__(self, delay_sec: float = 0.0) -> None:
        self.responses: list[tuple[int, dict[str, str], str]] = []
        self.deliveries: list[dict[str, Any]] = []
        self.delay_sec = delay_sec
        self._lock = threading.Lock()
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8")) if raw else None
                if owner.delay_sec > 0:
                    time.sleep(owner.delay_sec)
                with owner._lock:
                    owner.deliveries.append(body)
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
        return f"http://127.0.0.1:{self.port}/api/webhooks/100/SecretTokenHardening"

    def __enter__(self) -> _ProgrammableWebhookTarget:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


def _run_cli(script_rel: str, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{SRC_DIR}:{env.get('PYTHONPATH', '')}".rstrip(":")
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / script_rel), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )


class TestRunnerHardening(unittest.TestCase):
    def test_partial_multichannel_failure_retries_only_failed_channel_then_acks(self) -> None:
        now_ms = 1735693200000
        with (
            _ProgrammableRestApi() as api,
            _ProgrammableWebhookTarget() as ch_a,
            _ProgrammableWebhookTarget() as ch_b,
            tempfile.TemporaryDirectory() as tmp,
        ):
            api.items = [
                {"id": 1, "group": "ops", "tag": "ERROR", "title": "Disk alert", "created_at_ms": now_ms}
            ]
            cfg = load_config_dict(
                {
                    "runtime": {"state_path": str(Path(tmp) / "state.json")},
                    "server": {"enabled": False},
                    "sources": [
                        {
                            "id": "poller",
                            "type": "http_json_poller",
                            "url": f"{api.base_url}/api/events",
                            "cursor_param": "since_id",
                            "skip_existing_on_first_run": False,
                            "event_mapping": {
                                "items_path": "events",
                                "id_path": "id",
                                "group_path": "group",
                                "tag_path": "tag",
                                "timestamp_path": "created_at_ms",
                                "timestamp_unit": "ms",
                                "title_template": "{title}",
                            },
                            "ack": {
                                "enabled": True,
                                "url_template": f"{api.base_url}/api/events/{{id}}/ack",
                            },
                        }
                    ],
                    "channels": [
                        {
                            "id": "ch_a",
                            "type": "discord_webhook",
                            "webhook_url": ch_a.webhook_url,
                            "webhook_url_env": "",
                            "max_retries": 0,
                        },
                        {
                            "id": "ch_b",
                            "type": "discord_webhook",
                            "webhook_url": ch_b.webhook_url,
                            "webhook_url_env": "",
                            "max_retries": 0,
                        },
                    ],
                    "routes": [
                        {
                            "id": "both_channels",
                            "source_id": "poller",
                            "channel_ids": ["ch_a", "ch_b"],
                        }
                    ],
                }
            )
            runner = NotifierRunner(cfg, now_ms_fn=lambda: now_ms)

            # Cycle 1: A succeeds (204), B fails (500) -> no ack, not marked sent
            ch_a.responses = [(204, {}, "")]
            ch_b.responses = [(500, {}, "down")]
            with self.assertLogs("notifierbot", level="ERROR"):
                s1 = runner.poll_once()
            self.assertEqual(s1.deliveries_ok, 1)
            self.assertEqual(s1.deliveries_failed, 1)
            self.assertEqual(api.acked_ids, [])
            self.assertFalse(runner.state.has_sent("poller", "1"))
            self.assertEqual(len(ch_a.deliveries), 1)
            self.assertEqual(len(ch_b.deliveries), 1)

            # Cycle 2: B recovers -> A must NOT be duplicated, B delivers, then ack & state commit
            ch_b.responses = [(204, {}, "")]
            s2 = runner.poll_once()
            self.assertEqual(s2.deliveries_ok, 1)
            self.assertEqual(s2.deliveries_failed, 0)
            self.assertEqual(s2.acks_ok, 1)
            self.assertEqual(len(ch_a.deliveries), 1)  # Zero duplicates to A!
            self.assertEqual(len(ch_b.deliveries), 2)
            self.assertEqual(api.acked_ids, ["1"])
            self.assertTrue(runner.state.has_sent("poller", "1"))
            self.assertEqual(runner.state.get_cursor("poller"), "1")

    def test_unmatched_event_skips_ack_and_failed_ack_still_dedups_sent_event(self) -> None:
        now_ms = 1735693200000
        with (
            _ProgrammableRestApi() as api,
            _ProgrammableWebhookTarget() as ch_a,
            tempfile.TemporaryDirectory() as tmp,
        ):
            api.items = [
                {"id": 1, "group": "ops", "tag": "DEBUG", "title": "Noise", "created_at_ms": now_ms},
                {"id": 2, "group": "ops", "tag": "ERROR", "title": "Real", "created_at_ms": now_ms},
            ]
            api.ack_status = 500
            cfg = load_config_dict(
                {
                    "runtime": {"state_path": str(Path(tmp) / "state.json")},
                    "server": {"enabled": False},
                    "sources": [
                        {
                            "id": "poller",
                            "type": "http_json_poller",
                            "url": f"{api.base_url}/api/events",
                            "cursor_param": "since_id",
                            "skip_existing_on_first_run": False,
                            "event_mapping": {
                                "items_path": "events",
                                "id_path": "id",
                                "group_path": "group",
                                "tag_path": "tag",
                                "title_template": "{title}",
                            },
                            "ack": {
                                "enabled": True,
                                "url_template": f"{api.base_url}/api/events/{{id}}/ack",
                            },
                        }
                    ],
                    "channels": [
                        {
                            "id": "ch_a",
                            "type": "discord_webhook",
                            "webhook_url": ch_a.webhook_url,
                            "webhook_url_env": "",
                            "max_retries": 0,
                        }
                    ],
                    "routes": [
                        {
                            "id": "errors_only",
                            "source_id": "poller",
                            "tags": ["ERROR"],
                            "channel_ids": ["ch_a"],
                        }
                    ],
                }
            )
            runner = NotifierRunner(cfg, now_ms_fn=lambda: now_ms)
            with self.assertLogs("notifierbot", level="WARNING"):
                s1 = runner.poll_once()

            self.assertEqual(s1.unmatched_events, 1)
            self.assertEqual(s1.deliveries_ok, 1)
            self.assertEqual(s1.acks_ok, 0)
            self.assertEqual(s1.acks_failed, 1)
            self.assertEqual(api.acked_ids, [])
            self.assertTrue(runner.state.has_sent("poller", "1"))
            self.assertTrue(runner.state.has_sent("poller", "2"))
            self.assertEqual(runner.state.get_cursor("poller"), "2")

    def test_descending_poller_order_preserves_prefix_safe_cursor(self) -> None:
        now_ms = 1735693200000
        with (
            _ProgrammableRestApi() as api,
            _ProgrammableWebhookTarget() as ch_a,
            tempfile.TemporaryDirectory() as tmp,
        ):
            # Newest-first response [12, 11, 10]
            api.items = [
                {"id": 12, "group": "g", "tag": "ERROR", "title": "E12", "created_at_ms": now_ms},
                {"id": 11, "group": "g", "tag": "ERROR", "title": "E11", "created_at_ms": now_ms},
                {"id": 10, "group": "g", "tag": "ERROR", "title": "E10", "created_at_ms": now_ms},
            ]
            cfg = load_config_dict(
                {
                    "runtime": {"state_path": str(Path(tmp) / "state.json")},
                    "server": {"enabled": False},
                    "sources": [
                        {
                            "id": "desc_poller",
                            "type": "http_json_poller",
                            "url": f"{api.base_url}/api/events",
                            "cursor_param": "since_id",
                            "skip_existing_on_first_run": False,
                            "order": "desc",
                            "event_mapping": {
                                "items_path": "events",
                                "id_path": "id",
                                "group_path": "group",
                                "tag_path": "tag",
                                "title_template": "{title}",
                            },
                        }
                    ],
                    "channels": [
                        {
                            "id": "ch_a",
                            "type": "discord_webhook",
                            "webhook_url": ch_a.webhook_url,
                            "webhook_url_env": "",
                            "max_retries": 0,
                        }
                    ],
                    "routes": [
                        {"id": "r1", "source_id": "desc_poller", "channel_ids": ["ch_a"]}
                    ],
                }
            )
            runner = NotifierRunner(cfg, now_ms_fn=lambda: now_ms)
            # Reversed order is [10, 11, 12]: 10 succeeds, 11 fails, 12 succeeds
            ch_a.responses = [(204, {}, ""), (500, {}, "fail 11"), (204, {}, "")]
            with self.assertLogs("notifierbot", level="ERROR"):
                s1 = runner.poll_once()

            self.assertEqual(s1.deliveries_ok, 2)
            self.assertEqual(s1.deliveries_failed, 1)
            # Cursor MUST stay at "10" (not jump to "12") so 11 is retried!
            self.assertEqual(runner.state.get_cursor("desc_poller"), "10")
            self.assertTrue(runner.state.has_sent("desc_poller", "10"))
            self.assertFalse(runner.state.has_sent("desc_poller", "11"))
            self.assertTrue(runner.state.has_sent("desc_poller", "12"))

            # Next poll retries only 11 and advances cursor cleanly to 12
            ch_a.responses = [(204, {}, "")]
            s2 = runner.poll_once()
            self.assertEqual(s2.deliveries_ok, 1)
            self.assertEqual(s2.skipped_duplicate, 1)
            self.assertEqual(runner.state.get_cursor("desc_poller"), "12")

    def test_once_mode_does_not_bind_webhook_server_port(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            occupied.bind(("127.0.0.1", 0))
            occupied.listen(1)
            busy_port = occupied.getsockname()[1]

            with tempfile.TemporaryDirectory() as tmp:
                cfg = load_config_dict(
                    {
                        "runtime": {"state_path": str(Path(tmp) / "state.json")},
                        "server": {"enabled": True, "host": "127.0.0.1", "port": busy_port},
                        "sources": [],
                        "channels": [],
                        "routes": [],
                    }
                )
                runner = NotifierRunner(cfg)
                exit_code = runner.run_forever(once=True, dry_run=True, install_signals=False)
                self.assertEqual(exit_code, 0)
                self.assertIsNone(runner.webhook_server)

    def test_warns_when_webhook_sources_enabled_with_server_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config_dict(
                {
                    "runtime": {"state_path": str(Path(tmp) / "state.json")},
                    "server": {"enabled": False},
                    "sources": [
                        {
                            "id": "hooks",
                            "type": "http_webhook_receiver",
                            "event_mapping": {"title_template": "{title}"},
                        }
                    ],
                    "channels": [{"id": "c", "type": "console"}],
                    "routes": [{"id": "r", "source_id": "hooks", "channel_ids": ["c"]}],
                }
            )
            runner = NotifierRunner(cfg)
            with self.assertLogs("notifierbot.runtime", level="WARNING") as logs:
                rc = runner.run_forever(once=True, install_signals=False)
            self.assertEqual(rc, 0)
            self.assertTrue(any("server.enabled is false" in line for line in logs.output))

    def test_discord_bounded_5xx_backoff_and_interruptible_shutdown_sleep(self) -> None:
        ev = NormalizedEvent(
            source_id="src",
            event_id="1",
            group_key="g",
            tag="ERROR",
            timestamp_utc="2025-01-01T00:00:00Z",
            timestamp_epoch_ms=1735689600000,
            title="Test",
            summary="Body",
            color_hex="#EF4444",
        )
        # 1) Bounded exponential backoff capped by rate_limit_max_wait_sec
        sleeps: list[float] = []
        with _ProgrammableWebhookTarget() as srv:
            srv.responses = [(500, {}, "e1"), (500, {}, "e2"), (500, {}, "e3"), (500, {}, "e4")]
            cfg = DiscordWebhookChannelConfig(
                id="dc",
                type="discord_webhook",
                enabled=True,
                webhook_url_env="",
                webhook_url=srv.webhook_url,
                username="Bot",
                avatar_url="",
                timeout_sec=5.0,
                max_retries=3,
                retry_backoff_sec=2.0,
                rate_limit_max_wait_sec=3.0,
                footer_template="",
            )
            ch = DiscordWebhookChannel(cfg, sleep_fn=sleeps.append)
            with self.assertLogs("notifierbot.channels.discord", level="WARNING"):
                res = ch.send(ev)
            self.assertFalse(res.ok)
            self.assertEqual(sleeps, [2.0, 3.0, 3.0])

        # 2) stop_event interrupts a long 429 retry_after sleep immediately
        stop_evt = threading.Event()
        with _ProgrammableWebhookTarget() as srv:
            srv.responses = [
                (429, {"Content-Type": "application/json"}, json.dumps({"retry_after": 30.0})),
            ]
            cfg = DiscordWebhookChannelConfig(
                id="dc",
                type="discord_webhook",
                enabled=True,
                webhook_url_env="",
                webhook_url=srv.webhook_url,
                username="Bot",
                avatar_url="",
                timeout_sec=5.0,
                max_retries=2,
                retry_backoff_sec=1.0,
                rate_limit_max_wait_sec=30.0,
                footer_template="",
            )
            ch = DiscordWebhookChannel(cfg, stop_event=stop_evt)
            timer = threading.Timer(0.1, stop_evt.set)
            timer.start()
            t0 = time.monotonic()
            try:
                with self.assertLogs("notifierbot.channels.discord", level="WARNING"):
                    res = ch.send(ev)
            finally:
                timer.cancel()
            elapsed = time.monotonic() - t0
            self.assertFalse(res.ok)
            self.assertLess(elapsed, 2.0)
            self.assertIn("interrupted", res.error.lower())


class TestWebhookErrorsAndConcurrency(unittest.TestCase):
    def test_webhook_server_error_codes_and_stale_received_count(self) -> None:
        mapping = EventMappingConfig(
            items_path="",
            id_path="id",
            group_path="service",
            default_group="srv",
            tag_path="level",
            default_tag="INFO",
            timestamp_path="ts",
            timestamp_unit="ms",
            title_template="{title}",
            summary_template="",
            link_url_template="",
            color_map={},
            default_color="#3B82F6",
            fields=(),
        )
        src = HttpWebhookReceiverSource(
            HttpWebhookReceiverSourceConfig(
                id="hooks",
                type="http_webhook_receiver",
                enabled=True,
                auth_token_env="MISSING_OR_SET_HOOK_ENV",
                auth_header="X-Secret",
                auth_scheme="",
                max_event_age_sec=60,
                event_mapping=mapping,
            )
        )
        fail_delivery = False

        def _on_events(
            _s: HttpWebhookReceiverSource, events: list[NormalizedEvent]
        ) -> WebhookDispatchSummary:
            if fail_delivery:
                return WebhookDispatchSummary(received=len(events), delivered=0, failed=1)
            return WebhookDispatchSummary(received=len(events), delivered=len(events), failed=0)

        server = WebhookServer(
            ServerConfig(enabled=True, host="127.0.0.1", port=0, max_body_bytes=4096),
            {"hooks": src},
            _on_events,
        )
        server.start()
        try:
            base = f"http://127.0.0.1:{server.bound_port}"

            # Missing auth env var -> 500 without leaking internals
            with patch.dict(os.environ, {}, clear=True):
                req_500 = urllib.request.Request(
                    f"{base}/hooks/hooks",
                    data=b'{"title":"hi"}',
                    method="POST",
                    headers={"Content-Type": "application/json", "X-Secret": "x"},
                )
                with self.assertLogs("notifierbot.sources.webhook_receiver", level="ERROR"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx500:
                        urllib.request.urlopen(req_500, timeout=5)
                self.assertEqual(ctx500.exception.code, 500)

            with patch.dict(os.environ, {"MISSING_OR_SET_HOOK_ENV": "tok"}, clear=False):
                # Invalid JSON -> 400
                req_400 = urllib.request.Request(
                    f"{base}/hooks/hooks",
                    data=b"{bad json",
                    method="POST",
                    headers={"Content-Type": "application/json", "X-Secret": "tok"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx400:
                    urllib.request.urlopen(req_400, timeout=5)
                self.assertEqual(ctx400.exception.code, 400)

                # Missing Content-Length -> 411
                conn = http.client.HTTPConnection("127.0.0.1", server.bound_port, timeout=5)
                try:
                    conn.putrequest("POST", "/hooks/hooks")
                    conn.putheader("X-Secret", "tok")
                    conn.endheaders()
                    resp_411 = conn.getresponse()
                    self.assertEqual(resp_411.status, 411)
                    resp_411.read()
                finally:
                    conn.close()

                # Stale event -> received == 1 and skipped_stale == 1
                stale_body = json.dumps(
                    {"id": "old1", "title": "Old", "ts": 1000000000000}
                ).encode("utf-8")
                req_stale = urllib.request.Request(
                    f"{base}/hooks/hooks",
                    data=stale_body,
                    method="POST",
                    headers={"Content-Type": "application/json", "X-Secret": "tok"},
                )
                with urllib.request.urlopen(req_stale, timeout=5) as resp_stale:
                    self.assertEqual(resp_stale.status, 200)
                    parsed = json.loads(resp_stale.read().decode("utf-8"))
                    self.assertEqual(parsed["received"], 1)
                    self.assertEqual(parsed["delivered"], 0)
                    self.assertEqual(parsed["skipped_stale"], 1)

                # Channel delivery failure -> 502
                fail_delivery = True
                fresh_body = json.dumps(
                    {"id": "fresh1", "title": "Fresh", "ts": int(time.time() * 1000)}
                ).encode("utf-8")
                req_502 = urllib.request.Request(
                    f"{base}/hooks/hooks",
                    data=fresh_body,
                    method="POST",
                    headers={"Content-Type": "application/json", "X-Secret": "tok"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx502:
                    urllib.request.urlopen(req_502, timeout=5)
                self.assertEqual(ctx502.exception.code, 502)
        finally:
            server.stop()

    def test_concurrent_duplicate_webhooks_report_skipped_duplicate(self) -> None:
        with _ProgrammableWebhookTarget(delay_sec=0.15) as dc, tempfile.TemporaryDirectory() as tmp:
            cfg = load_config_dict(
                {
                    "runtime": {"state_path": str(Path(tmp) / "state.json")},
                    "server": {"enabled": True, "host": "127.0.0.1", "port": 0},
                    "sources": [
                        {
                            "id": "hooks",
                            "type": "http_webhook_receiver",
                            "event_mapping": {
                                "items_path": "",
                                "id_path": "id",
                                "title_template": "{title}",
                            },
                        }
                    ],
                    "channels": [
                        {
                            "id": "dc",
                            "type": "discord_webhook",
                            "webhook_url": dc.webhook_url,
                            "webhook_url_env": "",
                            "max_retries": 0,
                        }
                    ],
                    "routes": [{"id": "r1", "source_id": "hooks", "channel_ids": ["dc"]}],
                }
            )
            runner = NotifierRunner(cfg)
            srv = runner.start_webhook_server()
            assert srv is not None
            try:
                url = f"http://127.0.0.1:{srv.bound_port}/hooks/hooks"
                payload = json.dumps({"id": "same-id", "title": "Concurrent"}).encode("utf-8")
                results: list[dict[str, Any]] = []

                def _post() -> None:
                    req = urllib.request.Request(
                        url,
                        data=payload,
                        method="POST",
                        headers={"Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        results.append(json.loads(resp.read().decode("utf-8")))

                t1 = threading.Thread(target=_post)
                t2 = threading.Thread(target=_post)
                t1.start()
                time.sleep(0.03)
                t2.start()
                t1.join(timeout=5)
                t2.join(timeout=5)

                self.assertEqual(len(results), 2)
                self.assertEqual(len(dc.deliveries), 1)
                self.assertEqual(sum(r["delivered"] for r in results), 1)
                self.assertEqual(sum(r["skipped_duplicate"] for r in results), 1)
            finally:
                runner.stop_webhook_server()


class TestEdgeCasesAndCliFlags(unittest.TestCase):
    def test_out_of_range_timestamps_and_malformed_urls_and_contains_filter(self) -> None:
        # Nanosecond timestamp out of range -> MappingError in parse_timestamp, None in format_value
        with self.assertRaises(MappingError):
            parse_timestamp(1735689600000000000, "ms")
        self.assertIsNone(format_value(1735689600000000000, "iso_utc"))
        self.assertIsNone(format_value("1735689600000000000", "iso_utc"))

        # map_raw_item_to_event gracefully falls back to now_ms and drops malformed IPv6 link URL
        mapping = EventMappingConfig(
            items_path="",
            id_path="id",
            group_path="",
            default_group="g",
            tag_path="",
            default_tag="INFO",
            timestamp_path="ts",
            timestamp_unit="ms",
            title_template="{title}",
            summary_template="",
            link_url_template="{url}",
            color_map={},
            default_color="#3B82F6",
            fields=(),
        )
        ev = map_raw_item_to_event(
            "src",
            {"id": "1", "title": "Hi", "ts": 1735689600000000000, "url": "http://[bad"},
            mapping,
            now_ms=1735689600000,
        )
        self.assertEqual(ev.timestamp_epoch_ms, 1735689600000)
        self.assertEqual(ev.link_url, "")

        # Valid full-placeholder link_url_template works end-to-end
        ev_valid = map_raw_item_to_event(
            "src",
            {"id": "2", "title": "Hi", "url": "https://example.com/status/2"},
            mapping,
            now_ms=1735689600000,
        )
        self.assertEqual(ev_valid.link_url, "https://example.com/status/2")

        # Invalid IPv6 URL in config raises ConfigError (not raw ValueError)
        with self.assertRaises(ConfigError):
            load_config_dict(
                {
                    "sources": [
                        {
                            "id": "p",
                            "type": "http_json_poller",
                            "url": "http://[bad",
                            "event_mapping": {"id_path": "id", "title_template": "{id}"},
                        }
                    ],
                    "channels": [],
                    "routes": [],
                }
            )

        # Whitespace-only auth_header/auth_token_env pair is normalized cleanly
        cfg_ok = load_config_dict(
            {
                "sources": [
                    {
                        "id": "p",
                        "type": "http_json_poller",
                        "url": "http://127.0.0.1:9000/events",
                        "auth_header": "   ",
                        "auth_token_env": "   ",
                        "event_mapping": {
                            "id_path": "id",
                            "title_template": "{id}",
                            "link_url_template": "{url}",
                        },
                    }
                ],
                "channels": [],
                "routes": [],
            }
        )
        self.assertEqual(cfg_ok.sources[0].id, "p")

        # One blank + one non-blank auth pair -> ConfigError
        with self.assertRaises(ConfigError):
            load_config_dict(
                {
                    "sources": [
                        {
                            "id": "p",
                            "type": "http_json_poller",
                            "url": "http://127.0.0.1:9000/events",
                            "auth_header": "Authorization",
                            "auth_token_env": "   ",
                            "event_mapping": {"id_path": "id", "title_template": "{id}"},
                        }
                    ],
                    "channels": [],
                    "routes": [],
                }
            )

        # contains with list against dict must return False without TypeError
        self.assertFalse(
            evaluate_filter(
                FilterRuleConfig(path="meta", op="contains", value=["a", "b"]),
                {"meta": {"a": 1}},
            )
        )

    def test_state_null_cursor_and_synthetic_retry_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "sources": {
                            "s1": {
                                "initialized": True,
                                "last_cursor": None,
                                "sent_ids": [],
                                "updated_at_utc": None,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            store = StateStore(state_path)
            self.assertEqual(store.get_cursor("s1"), "")

            # SyntheticSource regenerates same event if previous delivery wasn't committed
            syn = SyntheticSource(
                SyntheticSourceConfig(
                    id="syn",
                    type="synthetic",
                    enabled=True,
                    poll_interval_sec=1.0,
                    events_per_poll=1,
                    seed=1,
                    groups=("g",),
                    tags=("INFO",),
                    color_map={},
                    default_color="#3B82F6",
                )
            )
            b1 = syn.poll(store, now_ms=1735689600000, dry_run=False)
            b2 = syn.poll(store, now_ms=1735689601000, dry_run=False)
            self.assertEqual(b1.events[0].event_id, "1")
            self.assertEqual(b2.events[0].event_id, "1")

            # dry_run advances sequentially without mutating store
            d1 = syn.poll(store, now_ms=1735689600000, dry_run=True)
            d2 = syn.poll(store, now_ms=1735689601000, dry_run=True)
            self.assertEqual(d1.events[0].event_id, "1")
            self.assertEqual(d2.events[0].event_id, "2")

    def test_cli_flags_utc_logging_corrupt_state_and_non_default_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)

            # Verify CLI logs emit true UTC timestamps matching datetime.now(timezone.utc)
            utc_before = datetime.now(timezone.utc)
            p_utc = _run_cli("apps/notifier_app.py", ["--once"], cwd=workdir)
            utc_after = datetime.now(timezone.utc)
            self.assertEqual(p_utc.returncode, 0, msg=p_utc.stderr)
            first_token = p_utc.stderr.splitlines()[0].split()[0]
            self.assertTrue(first_token.endswith("Z"), msg=f"Expected UTC Z timestamp, got {first_token}")
            logged_dt = datetime.fromisoformat(first_token.replace("Z", "+00:00"))
            self.assertGreaterEqual(logged_dt, utc_before.replace(microsecond=0))
            self.assertLessEqual(logged_dt, utc_after.replace(microsecond=0))

            # --version
            p_ver = _run_cli("apps/notifier_app.py", ["--version"], cwd=workdir)
            self.assertEqual(p_ver.returncode, 0)
            self.assertIn(f"NotifierBot {__version__}", p_ver.stdout)

            # --max-cycles 0 -> exit 2
            p_zero = _run_cli("apps/notifier_app.py", ["--max-cycles", "0"], cwd=workdir)
            self.assertEqual(p_zero.returncode, 2)

            # Non-default path ending in misconfigs/notifier.json must NOT auto-bootstrap
            bad_path = workdir / "misconfigs" / "notifier.json"
            p_missing = _run_cli("apps/notifier_app.py", [str(bad_path)], cwd=workdir)
            self.assertEqual(p_missing.returncode, 2)
            self.assertFalse(bad_path.exists())

            # --test-send failure when Discord env var is unset -> exit 1
            cfg_fail = workdir / "fail_test.json"
            cfg_fail.write_text(
                json.dumps(
                    {
                        "sources": [],
                        "channels": [
                            {
                                "id": "dc",
                                "type": "discord_webhook",
                                "webhook_url_env": "DEFINITELY_UNSET_TEST_ENV_VAR",
                                "webhook_url": "",
                            }
                        ],
                        "routes": [],
                    }
                ),
                encoding="utf-8",
            )
            p_test_fail = _run_cli("apps/notifier_app.py", [str(cfg_fail), "--test-send"], cwd=workdir)
            self.assertEqual(p_test_fail.returncode, 1)

            # Corrupt state.json -> clean exit code 1 (no raw traceback)
            bad_state = workdir / "corrupt_state.json"
            bad_state.write_text("{corrupt", encoding="utf-8")
            cfg_corrupt = workdir / "corrupt_cfg.json"
            cfg_corrupt.write_text(
                json.dumps(
                    {
                        "runtime": {"state_path": str(bad_state)},
                        "sources": [],
                        "channels": [],
                        "routes": [],
                    }
                ),
                encoding="utf-8",
            )
            p_corrupt = _run_cli("apps/notifier_app.py", [str(cfg_corrupt), "--once"], cwd=workdir)
            self.assertEqual(p_corrupt.returncode, 1)
            self.assertIn("Runtime initialization error", p_corrupt.stderr)
            self.assertNotIn("Traceback", p_corrupt.stderr)


if __name__ == "__main__":
    unittest.main()
