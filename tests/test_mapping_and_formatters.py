"""Tests for dot-path extraction, embedded JSON strings, formatters, event mapping, and security masking."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from notifierbot.config import (
    HttpJsonPollerSourceConfig,
    default_templates_dir,
    load_source_file,
)
from notifierbot.mapping import (
    MappingError,
    extract_dot_path,
    extract_items_from_payload,
    format_value,
    map_raw_item_to_event,
    parse_hex_color,
    parse_timestamp,
    render_template,
)
from notifierbot.security import (
    REDACTED,
    SecretResolutionError,
    mask_url,
    resolve_auth_header,
    sanitize_text,
)


class TestDotPathAndMapping(unittest.TestCase):
    def test_extract_dot_path_nested_lists_and_embedded_json(self) -> None:
        payload = {
            "meta": {"items": [{"name": "first"}, {"name": "second"}]},
            "payload_json": json.dumps({"reason": "threshold met", "scores": {"up": 0.72}}),
        }
        self.assertEqual(extract_dot_path(payload, ""), (True, payload))
        self.assertEqual(extract_dot_path(payload, "meta.items.1.name"), (True, "second"))
        self.assertEqual(extract_dot_path(payload, "payload_json.reason"), (True, "threshold met"))
        self.assertEqual(extract_dot_path(payload, "payload_json.scores.up"), (True, 0.72))
        self.assertEqual(extract_dot_path(payload, "meta.items.9.name"), (False, None))
        self.assertEqual(extract_dot_path(payload, "missing.key"), (False, None))

    def test_format_value_all_builtin_formats(self) -> None:
        self.assertEqual(format_value("hello", "raw"), "hello")
        self.assertEqual(format_value(True, "raw"), "true")
        self.assertIsNone(format_value(None, "raw"))

        self.assertEqual(format_value(0.82, "percent"), "82.0%")
        self.assertEqual(format_value(0.025, "signed_percent"), "+2.50%")
        self.assertEqual(format_value(-0.0125, "signed_percent"), "-1.25%")
        self.assertEqual(format_value(-0.0, "signed_percent"), "+0.00%")

        self.assertEqual(format_value(82.0, "percent_100"), "82.0%")
        self.assertEqual(format_value(2.5, "signed_percent_100"), "+2.50%")

        self.assertEqual(format_value(102345.678, "float2"), "102345.68")
        self.assertEqual(format_value(0.123456, "float4"), "0.1235")
        self.assertEqual(format_value(3, "int"), "3")
        self.assertEqual(format_value(3.6, "int"), "4")
        self.assertEqual(format_value(1735689600000, "iso_utc"), "2025-01-01T00:00:00Z")
        self.assertEqual(format_value(1735689600, "iso_utc"), "2025-01-01T00:00:00Z")
        self.assertEqual(
            format_value("2025-01-01T02:00:00+02:00", "iso_utc"),
            "2025-01-01T00:00:00Z",
        )

        # Reject booleans and non-finite numbers cleanly by returning None
        self.assertIsNone(format_value(True, "percent"))
        self.assertIsNone(format_value(False, "int"))
        self.assertIsNone(format_value(float("nan"), "float2"))
        self.assertIsNone(format_value(float("inf"), "float4"))
        self.assertIsNone(format_value("not_a_number", "signed_percent"))

    def test_render_template_and_hex_color(self) -> None:
        raw = {"service": "worker", "nested": {"msg": "ok"}}
        rendered = render_template(
            "[{{tag}}] {service}: {nested.msg} ({missing}) #{event_id}",
            raw,
            builtins={"event_id": "42"},
        )
        self.assertEqual(rendered, "[{tag}] worker: ok () #42")
        self.assertEqual(parse_hex_color("#22C55E"), 0x22C55E)

    def test_parse_timestamp_variants(self) -> None:
        ms, iso = parse_timestamp(1735689600000, "ms")
        self.assertEqual(ms, 1735689600000)
        self.assertEqual(iso, "2025-01-01T00:00:00Z")

        ms_s, iso_s = parse_timestamp(1735689600, "s")
        self.assertEqual(ms_s, 1735689600000)
        self.assertEqual(iso_s, "2025-01-01T00:00:00Z")

        ms_iso, iso_iso = parse_timestamp("2025-01-01T00:00:00Z", "iso")
        self.assertEqual(ms_iso, 1735689600000)
        self.assertEqual(iso_iso, "2025-01-01T00:00:00Z")

    def test_example_tradingbot_template_maps_realistic_alert_payload(self) -> None:
        src = load_source_file(
            default_templates_dir() / "sources" / "example_tradingbot_alerts.json"
        )
        assert isinstance(src, HttpJsonPollerSourceConfig)
        response = {
            "alerts": [
                {
                    "id": 17,
                    "asset_id": "btc_1h",
                    "symbol": "BTCUSDT",
                    "timeframe": "1h",
                    "created_at_ms": 1735693200000,
                    "action": "LONG",
                    "confidence": 0.642,
                    "consecutive_hits": 2,
                    "payload": {
                        "expected_move_pct": 0.025,
                        "estimated_tp": 102500.5,
                        "estimated_sl": None,
                        "risk_reward": 2.4,
                        "signal": {"long": 0.642, "hold": 0.258, "short": 0.100},
                        "reason": "Directional edge confirmed",
                    },
                }
            ]
        }
        items = extract_items_from_payload(response, src.event_mapping.items_path)
        self.assertEqual(len(items), 1)
        event = map_raw_item_to_event(src.id, items[0], src.event_mapping)
        self.assertEqual(event.event_id, "17")
        self.assertEqual(event.group_key, "btc_1h")
        self.assertEqual(event.tag, "LONG")
        self.assertEqual(event.title, "BTCUSDT (1h) — LONG")
        self.assertEqual(event.summary, "Directional edge confirmed")
        self.assertEqual(event.color_hex, "#22C55E")
        self.assertEqual(event.timestamp_utc, "2025-01-01T01:00:00Z")

        fields_map = {f.name: f.value for f in event.fields}
        self.assertEqual(fields_map["Confidence"], "64.2%")
        self.assertEqual(fields_map["Expected Move"], "+2.50%")
        self.assertEqual(fields_map["Risk / Reward"], "2.40")
        self.assertEqual(fields_map["Estimated TP"], "102500.50")
        self.assertNotIn("Estimated SL", fields_map)  # null field cleanly omitted
        self.assertEqual(fields_map["Consecutive Hits"], "2")
        self.assertEqual(fields_map["P(LONG)"], "64.2%")
        self.assertEqual(fields_map["P(HOLD)"], "25.8%")
        self.assertEqual(fields_map["P(SHORT)"], "10.0%")

    def test_extract_single_object_and_generated_id(self) -> None:
        src = load_source_file(
            default_templates_dir() / "sources" / "example_webhook_receiver.json"
        )
        single_payload = {"service": "backup", "level": "OK", "title": "Done", "message": "All good"}
        items = extract_items_from_payload(single_payload, src.event_mapping.items_path)
        self.assertEqual(len(items), 1)
        event = map_raw_item_to_event(
            src.id, items[0], src.event_mapping, allow_generated_id=True
        )
        self.assertTrue(event.event_id.startswith("gen-"))
        self.assertEqual(event.group_key, "backup")
        self.assertEqual(event.tag, "OK")
        with self.assertRaises(MappingError):
            map_raw_item_to_event(src.id, items[0], src.event_mapping, allow_generated_id=False)


class TestSecurityMasking(unittest.TestCase):
    def test_mask_url_redacts_webhook_tokens_userinfo_and_query_secrets(self) -> None:
        discord_url = "https://discord.com/api/webhooks/123456789/SuperSecretTokenXYZ?wait=true&token=abc"
        masked = mask_url(discord_url)
        self.assertNotIn("SuperSecretTokenXYZ", masked)
        self.assertNotIn("abc", masked)
        self.assertIn("/api/webhooks/123456789/**REDACTED**", masked)
        self.assertIn("wait=true", masked)

        auth_url = "https://user:topsecret@api.example.com/events?api_key=k123&limit=10"
        masked_auth = mask_url(auth_url)
        self.assertNotIn("topsecret", masked_auth)
        self.assertNotIn("k123", masked_auth)
        self.assertIn("limit=10", masked_auth)

    def test_sanitize_text_and_resolve_auth_header(self) -> None:
        msg = "POST https://discord.com/api/webhooks/999/secret_tok failed with token my-raw-secret"
        cleaned = sanitize_text(msg, secrets=["my-raw-secret"])
        self.assertNotIn("secret_tok", cleaned)
        self.assertNotIn("my-raw-secret", cleaned)
        self.assertIn(REDACTED, cleaned)

        with patch.dict(os.environ, {"TEST_TOKEN_ENV": "tok123"}, clear=False):
            self.assertEqual(
                resolve_auth_header("Authorization", "TEST_TOKEN_ENV", "Bearer"),
                ("Authorization", "Bearer tok123"),
            )
            self.assertEqual(
                resolve_auth_header("X-Hook-Secret", "TEST_TOKEN_ENV", ""),
                ("X-Hook-Secret", "tok123"),
            )

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SecretResolutionError):
                resolve_auth_header("Authorization", "MISSING_TOKEN_ENV", "Bearer")


if __name__ == "__main__":
    unittest.main()
