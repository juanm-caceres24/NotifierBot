"""Tests for SOURCE_REGISTRY, SyntheticSource, HttpJsonPollerSource, and WebhookServer."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from notifierbot.config import (
    AckConfig,
    EventMappingConfig,
    FieldMappingConfig,
    HttpJsonPollerSourceConfig,
    HttpWebhookReceiverSourceConfig,
    ServerConfig,
    SyntheticSourceConfig,
)
from notifierbot.models import NormalizedEvent
from notifierbot.sources import (
    SOURCE_REGISTRY,
    BaseSource,
    HttpJsonPollerSource,
    HttpWebhookReceiverSource,
    PollBatch,
    SourceError,
    SyntheticSource,
    WebhookDispatchSummary,
    WebhookServer,
    create_source,
    register_source,
)
from notifierbot.state import StateStore


class _MockRestApiServer:
    """Local mock JSON REST API with incremental since_id and POST /ack endpoints."""

    def __init__(self, expected_auth: str = "") -> None:
        self.items: list[dict[str, Any]] = []
        self.acked_ids: list[str] = []
        self.poll_queries: list[dict[str, list[str]]] = []
        self.expected_auth = expected_auth
        self.fail_next_get = False
        self._lock = threading.Lock()
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def _send_json(self, code: int, payload: Any) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                if owner.expected_auth and self.headers.get("Authorization") != owner.expected_auth:
                    self._send_json(401, {"error": "unauthorized"})
                    return
                with owner._lock:
                    if owner.fail_next_get:
                        owner.fail_next_get = False
                        self._send_json(503, {"error": "unavailable"})
                        return
                    parsed = urlsplit(self.path)
                    qs = parse_qs(parsed.query)
                    owner.poll_queries.append(qs)
                    since = int(qs["since_id"][0]) if "since_id" in qs else 0
                    filtered = [it for it in owner.items if int(it["id"]) > since]
                self._send_json(200, {"events": filtered})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                parts = [p for p in parsed.path.split("/") if p]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "events" and parts[3] == "ack":
                    with owner._lock:
                        owner.acked_ids.append(parts[2])
                    self._send_json(200, {"acked": parts[2]})
                    return
                self._send_json(404, {"error": "not found"})

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> _MockRestApiServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


def _sample_mapping() -> EventMappingConfig:
    return EventMappingConfig(
        items_path="events",
        id_path="id",
        group_path="service",
        default_group="default",
        tag_path="severity",
        default_tag="INFO",
        timestamp_path="created_at_ms",
        timestamp_unit="ms",
        title_template="[{severity}] {service} — {title}",
        summary_template="{message}",
        link_url_template="",
        color_map={"OK": "#22C55E", "ERROR": "#EF4444"},
        default_color="#3B82F6",
        fields=(FieldMappingConfig(name="Latency", path="latency_ms", format="float2", inline=True),),
    )


class TestSyntheticAndRegistry(unittest.TestCase):
    def test_synthetic_source_is_deterministic_and_advances_across_restarts(self) -> None:
        cfg = SyntheticSourceConfig(
            id="demo_synthetic",
            type="synthetic",
            enabled=True,
            poll_interval_sec=1.0,
            events_per_poll=2,
            seed=42,
            groups=("svc_a", "svc_b"),
            tags=("INFO", "OK"),
            color_map={"INFO": "#3B82F6", "OK": "#22C55E"},
            default_color="#3B82F6",
        )
        with tempfile.TemporaryDirectory() as tmp:
            store1 = StateStore(Path(tmp) / "state1.json")
            src1 = create_source(cfg)
            self.assertIsInstance(src1, SyntheticSource)
            batch1 = src1.poll(store1, now_ms=1735689600000)
            self.assertEqual([e.event_id for e in batch1.events], ["1", "2"])

            store2 = StateStore(Path(tmp) / "state2.json")
            src2 = SyntheticSource(cfg)
            batch2 = src2.poll(store2, now_ms=1735689600000)
            self.assertEqual([e.title for e in batch1.events], [e.title for e in batch2.events])

            # Record sent and create fresh instance -> continues from ID 3
            for ev in batch1.events:
                store1.record_sent(cfg.id, ev.event_id, cursor=ev.event_id)
            src3 = SyntheticSource(cfg)
            batch3 = src3.poll(store1, now_ms=1735689605000)
            self.assertEqual([e.event_id for e in batch3.events], ["3", "4"])

    def test_source_registry_supports_custom_plugins(self) -> None:
        class _CustomSource(BaseSource):
            def poll(self, state: StateStore, *, now_ms: int | None = None) -> PollBatch:
                return PollBatch()

        register_source("custom_test", _CustomSource)
        try:
            self.assertIn("custom_test", SOURCE_REGISTRY)
            cfg = SyntheticSourceConfig(
                id="c1",
                type="custom_test",
                enabled=True,
                poll_interval_sec=1.0,
                events_per_poll=1,
                seed=1,
                groups=("g",),
                tags=("INFO",),
                color_map={},
                default_color="#3B82F6",
            )
            self.assertIsInstance(create_source(cfg), _CustomSource)
        finally:
            SOURCE_REGISTRY.pop("custom_test", None)


class TestHttpJsonPollerSource(unittest.TestCase):
    def _make_poller_cfg(
        self,
        base_url: str,
        *,
        skip_first: bool = True,
        max_age_sec: int = 0,
        ack_enabled: bool = True,
        auth_token_env: str = "",
        auth_header: str = "",
    ) -> HttpJsonPollerSourceConfig:
        return HttpJsonPollerSourceConfig(
            id="api_events",
            type="http_json_poller",
            enabled=True,
            url=f"{base_url}/api/events",
            method="GET",
            query_params={"limit": "50"},
            headers={},
            auth_token_env=auth_token_env,
            auth_header=auth_header,
            auth_scheme="Bearer",
            poll_interval_sec=5.0,
            timeout_sec=5.0,
            cursor_param="since_id",
            cursor_initial="",
            skip_existing_on_first_run=skip_first,
            max_event_age_sec=max_age_sec,
            event_mapping=_sample_mapping(),
            ack=AckConfig(
                enabled=ack_enabled,
                method="POST",
                url_template=f"{base_url}/api/events/{{id}}/ack",
                headers={},
                auth_token_env="",
                auth_header="",
                auth_scheme="Bearer",
                timeout_sec=5.0,
            ),
        )

    def test_first_run_skip_cursor_progression_and_ack(self) -> None:
        now_ms = 1735689600000
        with _MockRestApiServer(expected_auth="Bearer secret-poll-tok") as api:
            api.items = [
                {"id": 1, "service": "web", "severity": "OK", "title": "Old 1", "message": "m1", "created_at_ms": now_ms - 5000},
                {"id": 2, "service": "web", "severity": "OK", "title": "Old 2", "message": "m2", "created_at_ms": now_ms - 4000},
            ]
            with tempfile.TemporaryDirectory() as tmp:
                store = StateStore(Path(tmp) / "state.json")
                cfg = self._make_poller_cfg(
                    api.base_url,
                    skip_first=True,
                    ack_enabled=True,
                    auth_token_env="POLL_AUTH_TOK",
                    auth_header="Authorization",
                )
                src = HttpJsonPollerSource(cfg)

                with patch.dict(os.environ, {"POLL_AUTH_TOK": "secret-poll-tok"}, clear=False):
                    # First poll skips existing backlog and initializes cursor=2
                    batch1 = src.poll(store, now_ms=now_ms)
                    self.assertEqual(batch1.events, ())
                    self.assertEqual(batch1.skipped_initial, 2)
                    self.assertTrue(store.is_initialized(cfg.id))
                    self.assertEqual(store.get_cursor(cfg.id), "2")
                    self.assertEqual(api.acked_ids, [])

                    # New event arrives -> fetched with since_id=2
                    api.items.append(
                        {"id": 3, "service": "db", "severity": "ERROR", "title": "Disk full", "message": "98%", "created_at_ms": now_ms}
                    )
                    batch2 = src.poll(store, now_ms=now_ms + 1000)
                    self.assertEqual([e.event_id for e in batch2.events], ["3"])
                    self.assertEqual(api.poll_queries[-1]["since_id"], ["2"])

                    # Explicit ack works after delivery
                    self.assertTrue(src.should_ack())
                    self.assertTrue(src.acknowledge(batch2.events[0]))
                    self.assertEqual(api.acked_ids, ["3"])

    def test_first_run_empty_still_marks_initialized_and_filters_stale_events(self) -> None:
        now_ms = 1735689600000
        with _MockRestApiServer() as api:
            with tempfile.TemporaryDirectory() as tmp:
                store = StateStore(Path(tmp) / "state.json")
                cfg = self._make_poller_cfg(
                    api.base_url, skip_first=True, max_age_sec=60, ack_enabled=False
                )
                src = HttpJsonPollerSource(cfg)

                # First poll sees 0 items -> must still mark initialized
                b1 = src.poll(store, now_ms=now_ms)
                self.assertEqual(b1.skipped_initial, 0)
                self.assertTrue(store.is_initialized(cfg.id))

                # Second poll receives one stale item (>60s old) and one fresh item
                api.items = [
                    {"id": 10, "service": "cron", "severity": "ERROR", "title": "Stale", "message": "", "created_at_ms": now_ms - 120_000},
                    {"id": 11, "service": "cron", "severity": "OK", "title": "Fresh", "message": "", "created_at_ms": now_ms - 5_000},
                ]
                b2 = src.poll(store, now_ms=now_ms)
                self.assertEqual(b2.skipped_stale, 1)
                self.assertEqual([e.event_id for e in b2.events], ["11"])
                self.assertFalse(src.should_ack())
                self.assertFalse(src.acknowledge(b2.events[0]))

                # Transient 503 raises SourceError cleanly
                api.fail_next_get = True
                with self.assertRaises(SourceError):
                    src.poll(store, now_ms=now_ms + 1000)


class TestWebhookReceiverAndServer(unittest.TestCase):
    def test_webhook_server_health_auth_validation_and_dispatch(self) -> None:
        mapping = EventMappingConfig(
            items_path="",
            id_path="id",
            group_path="service",
            default_group="server",
            tag_path="level",
            default_tag="INFO",
            timestamp_path="",
            timestamp_unit="iso",
            title_template="[{level}] {service} — {title}",
            summary_template="{message}",
            link_url_template="",
            color_map={"OK": "#22C55E", "ERROR": "#EF4444"},
            default_color="#3B82F6",
            fields=(),
        )
        src_cfg = HttpWebhookReceiverSourceConfig(
            id="server_hooks",
            type="http_webhook_receiver",
            enabled=True,
            auth_token_env="HOOK_SECRET_ENV",
            auth_header="X-Hook-Token",
            auth_scheme="",
            max_event_age_sec=0,
            event_mapping=mapping,
        )
        src = HttpWebhookReceiverSource(src_cfg)
        captured: list[NormalizedEvent] = []

        def _on_events(
            source: HttpWebhookReceiverSource, events: list[NormalizedEvent]
        ) -> WebhookDispatchSummary:
            captured.extend(events)
            return WebhookDispatchSummary(received=len(events), delivered=len(events), failed=0)

        server = WebhookServer(
            ServerConfig(enabled=True, host="127.0.0.1", port=0, max_body_bytes=4096),
            {"server_hooks": src},
            _on_events,
        )
        server.start()
        try:
            base = f"http://127.0.0.1:{server.bound_port}"

            # GET /health
            with urllib.request.urlopen(f"{base}/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["sources"], ["server_hooks"])

            with patch.dict(os.environ, {"HOOK_SECRET_ENV": "top-secret-hook"}, clear=False):
                # Missing auth header -> 401
                req_unauth = urllib.request.Request(
                    f"{base}/hooks/server_hooks",
                    data=b'{"service":"backup","level":"OK","title":"Nightly"}',
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_unauth, timeout=5)
                self.assertEqual(ctx.exception.code, 401)

                # Unknown source -> 404
                req_404 = urllib.request.Request(
                    f"{base}/hooks/unknown",
                    data=b"{}",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx404:
                    urllib.request.urlopen(req_404, timeout=5)
                self.assertEqual(ctx404.exception.code, 404)

                # Oversized body -> 413
                req_big = urllib.request.Request(
                    f"{base}/hooks/server_hooks",
                    data=b"x" * 5000,
                    method="POST",
                    headers={"Content-Type": "application/json", "X-Hook-Token": "top-secret-hook"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx413:
                    urllib.request.urlopen(req_big, timeout=5)
                self.assertEqual(ctx413.exception.code, 413)

                # Valid POST without id -> auto-generates ID and dispatches
                req_ok = urllib.request.Request(
                    f"{base}/hooks/server_hooks",
                    data=json.dumps(
                        {"service": "backup", "level": "OK", "title": "Nightly", "message": "Completed"}
                    ).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json", "X-Hook-Token": "top-secret-hook"},
                )
                with urllib.request.urlopen(req_ok, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["received"], 1)
                    self.assertEqual(body["delivered"], 1)

                self.assertEqual(len(captured), 1)
                self.assertTrue(captured[0].event_id.startswith("gen-"))
                self.assertEqual(captured[0].title, "[OK] backup — Nightly")
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
