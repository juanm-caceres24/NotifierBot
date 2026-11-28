"""Tests for CHANNEL_REGISTRY, ConsoleChannel, and DiscordWebhookChannel."""

from __future__ import annotations

import io
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

from notifierbot.channels import (
    CHANNEL_REGISTRY,
    BaseChannel,
    ConsoleChannel,
    DiscordWebhookChannel,
    create_channel,
    register_channel,
)
from notifierbot.channels.discord_webhook import (
    MAX_CONTENT_LEN,
    MAX_DESCRIPTION_LEN,
    MAX_EMBED_TOTAL_CHARS,
    MAX_FIELD_NAME_LEN,
    MAX_FIELD_VALUE_LEN,
    MAX_FIELDS,
    MAX_TITLE_LEN,
    build_discord_payload,
    embed_total_chars,
)
from notifierbot.config import ConsoleChannelConfig, DiscordWebhookChannelConfig
from notifierbot.models import DeliveryResult, EventField, NormalizedEvent


def _sample_event(**overrides: Any) -> NormalizedEvent:
    base: dict[str, Any] = {
        "source_id": "service_api",
        "event_id": "101",
        "group_key": "node_eu",
        "tag": "ERROR",
        "timestamp_utc": "2025-01-01T12:00:00Z",
        "timestamp_epoch_ms": 1735732800000,
        "title": "High latency detected",
        "summary": "Latency exceeded 500ms threshold",
        "color_hex": "#EF4444",
        "fields": (
            EventField(name="Host", value="eu-01", inline=True),
            EventField(name="Latency", value="620.50", inline=True),
        ),
        "link_url": "https://status.example.com/events/101",
        "raw": {"id": 101, "host": "eu-01"},
    }
    base.update(overrides)
    return NormalizedEvent(**base)


class _MockDiscordServer:
    """Local mock HTTP server simulating Discord Webhook responses."""

    def __init__(self, responses: list[tuple[int, dict[str, str], str]]) -> None:
        self.responses = list(responses)
        self.received_requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                parsed_body = json.loads(raw_body.decode("utf-8")) if raw_body else None
                with server_ref._lock:
                    server_ref.received_requests.append(
                        {
                            "path": self.path,
                            "headers": dict(self.headers.items()),
                            "body": parsed_body,
                        }
                    )
                    if server_ref.responses:
                        status, hdrs, resp_body = server_ref.responses.pop(0)
                    else:
                        status, hdrs, resp_body = 204, {}, ""
                self.send_response(status)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                body_bytes = resp_body.encode("utf-8")
                if body_bytes:
                    self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                if body_bytes:
                    self.wfile.write(body_bytes)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def webhook_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/webhooks/123456789/VerySecretMockToken999"

    def __enter__(self) -> _MockDiscordServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


class TestConsoleAndRegistry(unittest.TestCase):
    def test_console_channel_output_and_dry_run(self) -> None:
        buf = io.StringIO()
        cfg = ConsoleChannelConfig(
            id="console", type="console", enabled=True, show_fields=True, include_raw=True
        )
        ch = create_channel(cfg, stream=buf)
        self.assertIsInstance(ch, ConsoleChannel)

        res = ch.send(_sample_event(), mention="<@&999>", dry_run=False)
        self.assertTrue(res.ok)
        self.assertFalse(res.skipped)
        text = buf.getvalue()
        self.assertIn("High latency detected", text)
        self.assertIn("Host: eu-01", text)
        self.assertIn("Mention: <@&999>", text)
        self.assertIn("Raw:", text)

        buf2 = io.StringIO()
        ch2 = ConsoleChannel(cfg, stream=buf2)
        res2 = ch2.send(_sample_event(), dry_run=True)
        self.assertTrue(res2.ok)
        self.assertTrue(res2.skipped)
        self.assertIn("[DRY-RUN]", buf2.getvalue())

    def test_channel_registry_allows_custom_plugin(self) -> None:
        class _DummyChannel(BaseChannel):
            def send(
                self,
                event: NormalizedEvent,
                *,
                mention: str = "",
                dry_run: bool = False,
            ) -> DeliveryResult:
                return DeliveryResult(channel_id=self.channel_id, event_id=event.event_id, ok=True)

        register_channel("dummy_test", _DummyChannel)
        try:
            self.assertIn("dummy_test", CHANNEL_REGISTRY)
            cfg = ConsoleChannelConfig(id="d1", type="dummy_test", enabled=True)
            instance = create_channel(cfg)
            self.assertIsInstance(instance, _DummyChannel)
        finally:
            CHANNEL_REGISTRY.pop("dummy_test", None)


class TestDiscordWebhookChannel(unittest.TestCase):
    def _make_cfg(self, webhook_url: str = "", webhook_url_env: str = "", **overrides: Any) -> DiscordWebhookChannelConfig:
        base: dict[str, Any] = {
            "id": "discord_ops",
            "type": "discord_webhook",
            "enabled": True,
            "webhook_url_env": webhook_url_env,
            "webhook_url": webhook_url,
            "username": "NotifierBot",
            "avatar_url": "",
            "timeout_sec": 5.0,
            "max_retries": 3,
            "retry_backoff_sec": 0.5,
            "rate_limit_max_wait_sec": 10.0,
            "footer_template": "{source_id} | {group_key} | #{event_id}",
        }
        base.update(overrides)
        return DiscordWebhookChannelConfig(**base)

    def test_embed_builder_enforces_all_discord_limits(self) -> None:
        huge_fields = tuple(
            EventField(name=f"F{i}_" + ("N" * 300), value="V" * 1200, inline=True)
            for i in range(35)
        )
        ev = _sample_event(
            title="T" * 400,
            summary="D" * 5000,
            fields=huge_fields,
        )
        cfg = self._make_cfg(webhook_url="https://discord.com/api/webhooks/1/tok")
        payload = build_discord_payload(ev, cfg, mention="@" * 2500)

        self.assertLessEqual(len(payload["content"]), MAX_CONTENT_LEN)
        embed = payload["embeds"][0]
        self.assertLessEqual(len(embed["title"]), MAX_TITLE_LEN)
        self.assertLessEqual(len(embed.get("description", "")), MAX_DESCRIPTION_LEN)
        self.assertLessEqual(len(embed.get("fields", [])), MAX_FIELDS)
        for field in embed.get("fields", []):
            self.assertLessEqual(len(field["name"]), MAX_FIELD_NAME_LEN)
            self.assertLessEqual(len(field["value"]), MAX_FIELD_VALUE_LEN)
        self.assertLessEqual(embed_total_chars(embed), MAX_EMBED_TOTAL_CHARS)
        self.assertEqual(embed["color"], 0xEF4444)

    def test_discord_success_204_and_200(self) -> None:
        with _MockDiscordServer([(204, {}, ""), (200, {"Content-Type": "application/json"}, '{"id":"1"}')]) as srv:
            cfg = self._make_cfg(webhook_url=srv.webhook_url)
            ch = DiscordWebhookChannel(cfg)

            res1 = ch.send(_sample_event(), mention="<@&42>")
            self.assertTrue(res1.ok)
            self.assertEqual(res1.status_code, 204)
            self.assertEqual(res1.attempts, 1)

            res2 = ch.send(_sample_event(event_id="102"))
            self.assertTrue(res2.ok)
            self.assertEqual(res2.status_code, 200)

            self.assertEqual(len(srv.received_requests), 2)
            req = srv.received_requests[0]
            self.assertEqual(req["body"]["content"], "<@&42>")
            self.assertEqual(req["body"]["username"], "NotifierBot")
            self.assertIn("NotifierBot/", req["headers"].get("User-Agent", ""))
            embed = req["body"]["embeds"][0]
            self.assertEqual(embed["title"], "High latency detected")
            self.assertEqual(embed["footer"]["text"], "service_api | node_eu | #101")

    def test_discord_429_respects_retry_after_and_header(self) -> None:
        responses = [
            (429, {"Content-Type": "application/json"}, json.dumps({"retry_after": 1.75})),
            (429, {"Retry-After": "2.5"}, ""),
            (204, {}, ""),
        ]
        sleeps: list[float] = []
        with _MockDiscordServer(responses) as srv:
            cfg = self._make_cfg(webhook_url=srv.webhook_url, max_retries=3)
            ch = DiscordWebhookChannel(cfg, sleep_fn=sleeps.append)
            with self.assertLogs("notifierbot.channels.discord", level="WARNING") as logs:
                res = ch.send(_sample_event())
            self.assertTrue(res.ok)
            self.assertEqual(res.status_code, 204)
            self.assertEqual(res.attempts, 3)
            self.assertEqual(sleeps, [1.75, 2.5])
            for line in logs.output:
                self.assertNotIn("VerySecretMockToken999", line)
                self.assertIn("**REDACTED**", line)

    def test_discord_5xx_exponential_backoff_and_recovery(self) -> None:
        responses = [
            (500, {}, "internal error"),
            (503, {}, "unavailable"),
            (204, {}, ""),
        ]
        sleeps: list[float] = []
        with _MockDiscordServer(responses) as srv:
            cfg = self._make_cfg(webhook_url=srv.webhook_url, max_retries=3, retry_backoff_sec=0.5)
            ch = DiscordWebhookChannel(cfg, sleep_fn=sleeps.append)
            with self.assertLogs("notifierbot.channels.discord", level="WARNING") as logs:
                res = ch.send(_sample_event())
            self.assertTrue(res.ok)
            self.assertEqual(res.attempts, 3)
            self.assertEqual(sleeps, [0.5, 1.0])
            for line in logs.output:
                self.assertNotIn("VerySecretMockToken999", line)

    def test_discord_4xx_non_retryable_and_token_redacted_in_error(self) -> None:
        with _MockDiscordServer([(400, {}, "bad embed payload")]) as srv:
            sleeps: list[float] = []
            cfg = self._make_cfg(webhook_url=srv.webhook_url, max_retries=3)
            ch = DiscordWebhookChannel(cfg, sleep_fn=sleeps.append)
            with self.assertLogs("notifierbot.channels.discord", level="ERROR") as logs:
                res = ch.send(_sample_event())
            self.assertFalse(res.ok)
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.attempts, 1)
            self.assertEqual(sleeps, [])
            self.assertNotIn("VerySecretMockToken999", res.error)
            self.assertIn("**REDACTED**", res.error)
            for line in logs.output:
                self.assertNotIn("VerySecretMockToken999", line)
                self.assertIn("**REDACTED**", line)

    def test_discord_env_resolution_and_dry_run_without_env(self) -> None:
        cfg = self._make_cfg(webhook_url_env="TEST_DISCORD_HOOK_ENV")
        ch = DiscordWebhookChannel(cfg)

        with patch.dict(os.environ, {}, clear=True):
            # dry_run works without env exported
            dry = ch.send(_sample_event(), dry_run=True)
            self.assertTrue(dry.ok)
            self.assertTrue(dry.skipped)

            # live send fails cleanly naming only the env var
            fail = ch.send(_sample_event(), dry_run=False)
            self.assertFalse(fail.ok)
            self.assertIn("TEST_DISCORD_HOOK_ENV", fail.error)

        with _MockDiscordServer([(204, {}, "")]) as srv:
            with patch.dict(os.environ, {"TEST_DISCORD_HOOK_ENV": srv.webhook_url}, clear=False):
                ok = ch.send(_sample_event(), dry_run=False)
                self.assertTrue(ok.ok)


if __name__ == "__main__":
    unittest.main()
