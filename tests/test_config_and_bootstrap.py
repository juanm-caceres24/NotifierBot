"""Tests for strict JSON configuration validation, templates, bootstrap, and workspace init."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from notifierbot.config import (
    ConfigError,
    ConsoleChannelConfig,
    DiscordWebhookChannelConfig,
    HttpJsonPollerSourceConfig,
    HttpWebhookReceiverSourceConfig,
    SyntheticSourceConfig,
    bootstrap_minimal_config,
    default_templates_dir,
    init_config_workspace,
    load_channel_file,
    load_config,
    load_config_dict,
    load_source_file,
)


class TestTemplatesValidation(unittest.TestCase):
    """Validate every shipped template file using the real strict loaders."""

    def setUp(self) -> None:
        self.templates_dir = default_templates_dir()

    def test_root_notifier_template_is_valid_and_empty(self) -> None:
        cfg = load_config(self.templates_dir / "notifier.json")
        self.assertEqual(cfg.sources, ())
        self.assertEqual(cfg.channels, ())
        self.assertEqual(cfg.routes, ())
        self.assertFalse(cfg.server.enabled)
        self.assertEqual(cfg.runtime.max_sent_ids_per_source, 2000)

    def test_all_channel_templates_are_strictly_valid(self) -> None:
        channel_files = sorted((self.templates_dir / "channels").glob("*.json"))
        self.assertGreaterEqual(len(channel_files), 2)
        loaded_types = set()
        for path in channel_files:
            ch = load_channel_file(path)
            loaded_types.add(ch.type)
        self.assertIn("console", loaded_types)
        self.assertIn("discord_webhook", loaded_types)

    def test_all_source_templates_are_strictly_valid(self) -> None:
        source_files = sorted((self.templates_dir / "sources").glob("*.json"))
        self.assertGreaterEqual(len(source_files), 4)
        loaded_by_name = {}
        for path in source_files:
            src = load_source_file(path)
            loaded_by_name[path.name] = src
        self.assertIsInstance(loaded_by_name["demo_synthetic.json"], SyntheticSourceConfig)
        self.assertIsInstance(loaded_by_name["example_http_poller.json"], HttpJsonPollerSourceConfig)
        self.assertIsInstance(
            loaded_by_name["example_webhook_receiver.json"], HttpWebhookReceiverSourceConfig
        )
        tb = loaded_by_name["example_tradingbot_alerts.json"]
        self.assertIsInstance(tb, HttpJsonPollerSourceConfig)
        assert isinstance(tb, HttpJsonPollerSourceConfig)
        self.assertEqual(tb.cursor_param, "since_id")
        self.assertFalse(tb.ack.enabled)
        self.assertIn("/api/alerts/{id}/ack", tb.ack.url_template)
        field_formats = {f.path: f.format for f in tb.event_mapping.fields}
        self.assertEqual(field_formats["payload.expected_move_pct"], "signed_percent")
        self.assertEqual(field_formats["confidence"], "percent")


class TestStrictConfigValidation(unittest.TestCase):
    """Verify unknown-key rejection, bool-as-number rejection, and cross-reference checks."""

    def _base_valid_dict(self) -> dict:
        return {
            "runtime": {
                "state_path": "data/state.json",
                "max_sent_ids_per_source": 500,
                "log_level": "INFO",
                "error_backoff_sec": 2.0,
            },
            "server": {
                "enabled": False,
                "host": "127.0.0.1",
                "port": 8090,
                "max_body_bytes": 65536,
            },
            "sources": [
                {
                    "id": "src_a",
                    "type": "synthetic",
                    "enabled": True,
                    "poll_interval_sec": 1.0,
                    "events_per_poll": 1,
                    "seed": 7,
                    "groups": ["svc"],
                    "tags": ["INFO"],
                    "color_map": {"INFO": "#3B82F6"},
                    "default_color": "#3B82F6",
                }
            ],
            "channels": [
                {
                    "id": "ch_console",
                    "type": "console",
                    "enabled": True,
                    "show_fields": True,
                    "include_raw": False,
                }
            ],
            "routes": [
                {
                    "id": "route_1",
                    "enabled": True,
                    "source_id": "src_a",
                    "group_keys": ["*"],
                    "tags": ["*"],
                    "filters": [{"path": "score", "op": ">=", "value": 0.5}],
                    "channel_ids": ["ch_console"],
                    "mention": "",
                }
            ],
        }

    def test_valid_inline_config_loads(self) -> None:
        cfg = load_config_dict(self._base_valid_dict())
        self.assertEqual(len(cfg.sources), 1)
        self.assertEqual(len(cfg.channels), 1)
        self.assertEqual(len(cfg.routes), 1)

    def test_rejects_unknown_keys_everywhere(self) -> None:
        mutations = [
            lambda d: d.__setitem__("extra_root", 1),
            lambda d: d["runtime"].__setitem__("typo", True),
            lambda d: d["server"].__setitem__("unknown_opt", 1),
            lambda d: d["sources"][0].__setitem__("bogus", "x"),
            lambda d: d["channels"][0].__setitem__("extra", "y"),
            lambda d: d["routes"][0].__setitem__("priority", 1),
            lambda d: d["routes"][0]["filters"][0].__setitem__("extra", 2),
        ]
        for mutate in mutations:
            data = self._base_valid_dict()
            mutate(data)
            with self.assertRaises(ConfigError):
                load_config_dict(data)

    def test_rejects_booleans_for_int_and_float_fields(self) -> None:
        mutations = [
            lambda d: d["runtime"].__setitem__("max_sent_ids_per_source", True),
            lambda d: d["runtime"].__setitem__("error_backoff_sec", True),
            lambda d: d["server"].__setitem__("port", False),
            lambda d: d["server"].__setitem__("max_body_bytes", True),
            lambda d: d["sources"][0].__setitem__("poll_interval_sec", True),
            lambda d: d["sources"][0].__setitem__("events_per_poll", True),
            lambda d: d["sources"][0].__setitem__("seed", False),
            lambda d: d["routes"][0]["filters"][0].__setitem__("value", True),
        ]
        for mutate in mutations:
            data = self._base_valid_dict()
            mutate(data)
            with self.assertRaises(ConfigError):
                load_config_dict(data)

    def test_rejects_invalid_urls_timeouts_and_colors(self) -> None:
        data = self._base_valid_dict()
        data["channels"].append(
            {
                "id": "dc",
                "type": "discord_webhook",
                "webhook_url": "ftp://invalid.example/hook",
                "webhook_url_env": "",
            }
        )
        with self.assertRaises(ConfigError):
            load_config_dict(data)

        # Both webhook_url and webhook_url_env set -> rejected
        data = self._base_valid_dict()
        data["channels"].append(
            {
                "id": "dc",
                "type": "discord_webhook",
                "webhook_url": "https://discord.com/api/webhooks/1/tok",
                "webhook_url_env": "MY_ENV",
            }
        )
        with self.assertRaises(ConfigError):
            load_config_dict(data)

        # Neither webhook_url nor webhook_url_env set -> rejected
        data = self._base_valid_dict()
        data["channels"].append(
            {
                "id": "dc",
                "type": "discord_webhook",
                "webhook_url": "",
                "webhook_url_env": "",
            }
        )
        with self.assertRaises(ConfigError):
            load_config_dict(data)

        # Invalid hex color
        data = self._base_valid_dict()
        data["sources"][0]["default_color"] = "red"
        with self.assertRaises(ConfigError):
            load_config_dict(data)

        # Non-positive poll_interval_sec
        data = self._base_valid_dict()
        data["sources"][0]["poll_interval_sec"] = 0
        with self.assertRaises(ConfigError):
            load_config_dict(data)

    def test_rejects_cross_reference_and_duplicate_id_errors(self) -> None:
        # Unknown source_id in route
        data = self._base_valid_dict()
        data["routes"][0]["source_id"] = "missing_source"
        with self.assertRaises(ConfigError):
            load_config_dict(data)

        # Unknown channel_id in route
        data = self._base_valid_dict()
        data["routes"][0]["channel_ids"] = ["missing_channel"]
        with self.assertRaises(ConfigError):
            load_config_dict(data)

        # Duplicate channel_id inside same route
        data = self._base_valid_dict()
        data["routes"][0]["channel_ids"] = ["ch_console", "ch_console"]
        with self.assertRaises(ConfigError):
            load_config_dict(data)

        # Duplicate source id
        data = self._base_valid_dict()
        data["sources"].append(copy.deepcopy(data["sources"][0]))
        with self.assertRaises(ConfigError):
            load_config_dict(data)

        # Duplicate channel id
        data = self._base_valid_dict()
        data["channels"].append(copy.deepcopy(data["channels"][0]))
        with self.assertRaises(ConfigError):
            load_config_dict(data)

        # Duplicate route id
        data = self._base_valid_dict()
        data["routes"].append(copy.deepcopy(data["routes"][0]))
        with self.assertRaises(ConfigError):
            load_config_dict(data)

    def test_modular_config_path_and_nested_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sources").mkdir()
            (root / "channels").mkdir()
            (root / "sources" / "poller.json").write_text(
                (default_templates_dir() / "sources" / "example_http_poller.json").read_text(
                    encoding="utf-8"
                ),
                encoding="utf-8",
            )
            (root / "channels" / "dc.json").write_text(
                (default_templates_dir() / "channels" / "discord_example.json").read_text(
                    encoding="utf-8"
                ),
                encoding="utf-8",
            )
            cfg_file = root / "notifier.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "sources": [
                            {
                                "config_path": "sources/poller.json",
                                "poll_interval_sec": 3.0,
                                "ack": {"enabled": True},
                            }
                        ],
                        "channels": [
                            {
                                "config_path": "channels/dc.json",
                                "username": "CustomBot",
                            }
                        ],
                        "routes": [
                            {
                                "id": "r1",
                                "source_id": "example_api_events",
                                "channel_ids": ["discord_general"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_file)
            src = cfg.sources[0]
            ch = cfg.channels[0]
            assert isinstance(src, HttpJsonPollerSourceConfig)
            assert isinstance(ch, DiscordWebhookChannelConfig)
            self.assertEqual(src.poll_interval_sec, 3.0)
            self.assertTrue(src.ack.enabled)
            self.assertEqual(ch.username, "CustomBot")

            # Unknown key inside nested override must still be rejected
            cfg_file.write_text(
                json.dumps(
                    {
                        "sources": [
                            {
                                "config_path": "sources/poller.json",
                                "ack": {"enabled": True, "bogus_key": 1},
                            }
                        ],
                        "channels": [],
                        "routes": [],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(cfg_file)


class TestBootstrapAndInitWorkspace(unittest.TestCase):
    """Verify clean-dir auto-bootstrap, --with-demo idempotency, and embedded fallbacks."""

    def test_bootstrap_minimal_config_creates_once_and_never_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "configs" / "notifier.json"
            self.assertTrue(bootstrap_minimal_config(cfg_path))
            self.assertTrue(cfg_path.is_file())
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.sources, ())
            self.assertEqual(cfg.channels, ())
            self.assertEqual(cfg.routes, ())

            # Modify file and verify bootstrap does not overwrite
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            raw["runtime"]["log_level"] = "DEBUG"
            cfg_path.write_text(json.dumps(raw), encoding="utf-8")
            self.assertFalse(bootstrap_minimal_config(cfg_path))
            self.assertEqual(load_config(cfg_path).runtime.log_level, "DEBUG")

    def test_with_demo_on_existing_empty_config_preserves_settings_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "configs" / "notifier.json"
            bootstrap_minimal_config(cfg_path)

            # Customize runtime/server settings before running --with-demo
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            raw["runtime"]["log_level"] = "DEBUG"
            raw["server"]["port"] = 9999
            cfg_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

            first = init_config_workspace(cfg_path, with_demo=True)
            self.assertTrue(first.updated_notifier_json)
            self.assertTrue(first.demo_registered)

            loaded = load_config(cfg_path)
            self.assertEqual(loaded.runtime.log_level, "DEBUG")
            self.assertEqual(loaded.server.port, 9999)
            self.assertEqual([s.id for s in loaded.sources], ["demo_synthetic"])
            self.assertEqual([c.id for c in loaded.channels], ["console"])
            self.assertEqual([r.id for r in loaded.routes], ["demo_route"])

            # Second call must be strictly idempotent (zero duplicates, no file rewrite)
            second = init_config_workspace(cfg_path, with_demo=True)
            self.assertFalse(second.updated_notifier_json)
            loaded_again = load_config(cfg_path)
            self.assertEqual(len(loaded_again.sources), 1)
            self.assertEqual(len(loaded_again.channels), 1)
            self.assertEqual(len(loaded_again.routes), 1)

    def test_copy_examples_and_force_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "configs" / "notifier.json"
            res = init_config_workspace(cfg_path, copy_examples=True)
            cfg_dir = cfg_path.parent
            self.assertTrue((cfg_dir / "channels" / "console.json").is_file())
            self.assertTrue((cfg_dir / "channels" / "discord_example.json").is_file())
            self.assertTrue((cfg_dir / "sources" / "example_http_poller.json").is_file())
            self.assertTrue((cfg_dir / "sources" / "example_webhook_receiver.json").is_file())
            self.assertTrue((cfg_dir / "sources" / "example_tradingbot_alerts.json").is_file())
            self.assertEqual(len(res.overwritten_files), 0)

            # Edit console.json; without --force it is skipped, with --force it is reset
            console_path = cfg_dir / "channels" / "console.json"
            console_path.write_text('{"id":"console","type":"console","show_fields":false}\n', encoding="utf-8")
            res2 = init_config_workspace(cfg_path, copy_examples=True, force=False)
            self.assertIn(console_path, res2.skipped_files)
            ch = load_channel_file(console_path)
            assert isinstance(ch, ConsoleChannelConfig)
            self.assertFalse(ch.show_fields)

            res3 = init_config_workspace(cfg_path, copy_examples=True, force=True)
            self.assertIn(console_path, res3.overwritten_files)
            ch_reset = load_channel_file(console_path)
            assert isinstance(ch_reset, ConsoleChannelConfig)
            self.assertTrue(ch_reset.show_fields)

    def test_embedded_fallbacks_work_without_templates_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_templates = Path(tmp) / "nonexistent_templates"
            cfg_path = Path(tmp) / "configs" / "notifier.json"
            self.assertTrue(bootstrap_minimal_config(cfg_path, templates_dir=missing_templates))
            res = init_config_workspace(
                cfg_path,
                with_demo=True,
                copy_examples=True,
                templates_dir=missing_templates,
            )
            self.assertTrue(res.demo_registered)
            cfg = load_config(cfg_path)
            self.assertEqual([s.id for s in cfg.sources], ["demo_synthetic"])
            self.assertEqual([c.id for c in cfg.channels], ["console"])
            self.assertTrue((cfg_path.parent / "channels" / "discord_example.json").is_file())


if __name__ == "__main__":
    unittest.main()
