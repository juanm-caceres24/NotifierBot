"""Generic inbound HTTP webhook receiver source and embedded ThreadingHTTPServer."""

from __future__ import annotations

import hmac
import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from notifierbot import __version__
from notifierbot.config import HttpWebhookReceiverSourceConfig, ServerConfig
from notifierbot.mapping import (
    MappingError,
    extract_items_from_payload,
    map_raw_item_to_event,
    utc_now_ms_and_iso,
)
from notifierbot.models import NormalizedEvent
from notifierbot.security import SecretResolutionError, resolve_auth_header
from notifierbot.sources.base import BaseSource

LOGGER = logging.getLogger("notifierbot.sources.webhook_receiver")


@dataclass(frozen=True)
class WebhookDispatchSummary:
    """Summary returned by the runner callback for an inbound webhook request."""

    received: int
    delivered: int
    failed: int
    skipped_duplicate: int = 0
    skipped_stale: int = 0


class HttpWebhookReceiverSource(BaseSource):
    """Push-based source receiving JSON payloads via POST /hooks/{source_id}."""

    def __init__(self, config: HttpWebhookReceiverSourceConfig) -> None:
        super().__init__(config)
        self._hook_cfg = config

    @property
    def is_push(self) -> bool:
        return True

    def verify_auth(self, headers: Any) -> tuple[bool, int, str]:
        """Validate optional secret header using constant-time comparison."""
        if not self._hook_cfg.auth_header and not self._hook_cfg.auth_token_env:
            return True, 200, ""
        try:
            expected = resolve_auth_header(
                self._hook_cfg.auth_header,
                self._hook_cfg.auth_token_env,
                self._hook_cfg.auth_scheme,
                label=f"webhook source '{self.source_id}'",
            )
        except SecretResolutionError as exc:
            LOGGER.error("Webhook auth misconfigured for source=%s: %s", self.source_id, exc)
            return False, 500, "Webhook authentication misconfigured"

        assert expected is not None
        header_name, expected_val = expected
        received_val = headers.get(header_name)
        if not isinstance(received_val, str) or not hmac.compare_digest(
            received_val.strip(), expected_val
        ):
            return False, 401, "Unauthorized"
        return True, 200, ""

    def parse_payload(
        self,
        payload: Any,
        *,
        now_ms: int | None = None,
    ) -> tuple[list[NormalizedEvent], int]:
        """Extract and normalize events from an inbound JSON payload."""
        effective_now_ms, _ = utc_now_ms_and_iso(now_ms)
        raw_items = extract_items_from_payload(payload, self._hook_cfg.event_mapping.items_path)
        events: list[NormalizedEvent] = []
        skipped_stale = 0
        max_age_ms = self._hook_cfg.max_event_age_sec * 1000

        for item in raw_items:
            ev = map_raw_item_to_event(
                self.source_id,
                item,
                self._hook_cfg.event_mapping,
                now_ms=effective_now_ms,
                allow_generated_id=True,
            )
            if max_age_ms > 0 and (effective_now_ms - ev.timestamp_epoch_ms) > max_age_ms:
                skipped_stale += 1
                continue
            events.append(ev)

        return events, skipped_stale


class WebhookServer:
    """Embedded stdlib ThreadingHTTPServer exposing /health and POST /hooks/{source_id}."""

    def __init__(
        self,
        server_config: ServerConfig,
        sources: dict[str, HttpWebhookReceiverSource],
        on_events: Callable[[HttpWebhookReceiverSource, list[NormalizedEvent]], WebhookDispatchSummary],
    ) -> None:
        self._config = server_config
        self._sources = dict(sources)
        self._on_events = on_events
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def bound_port(self) -> int:
        if self._httpd is None:
            return self._config.port
        return int(self._httpd.server_address[1])

    @property
    def is_running(self) -> bool:
        return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self._httpd is not None:
            return

        owner = self

        class _WebhookHandler(BaseHTTPRequestHandler):
            timeout = 10.0

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                if path == "/health":
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "version": __version__,
                            "sources": sorted(owner._sources.keys()),
                        },
                    )
                    return
                self._send_json(404, {"error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                if not path.startswith("/hooks/"):
                    self._send_json(404, {"error": "Not found"})
                    return

                source_id = path[len("/hooks/") :].strip("/")
                if "/" in source_id or not source_id:
                    self._send_json(404, {"error": "Unknown webhook endpoint"})
                    return

                source = owner._sources.get(source_id)
                if source is None:
                    self._send_json(404, {"error": f"Unknown webhook source '{source_id}'"})
                    return

                auth_ok, auth_status, auth_err = source.verify_auth(self.headers)
                if not auth_ok:
                    self._send_json(auth_status, {"error": auth_err})
                    return

                raw_length = self.headers.get("Content-Length")
                if raw_length is None:
                    self._send_json(411, {"error": "Content-Length header required"})
                    return
                try:
                    content_length = int(raw_length)
                except ValueError:
                    self._send_json(400, {"error": "Invalid Content-Length header"})
                    return
                if content_length < 0:
                    self._send_json(400, {"error": "Invalid Content-Length header"})
                    return
                if content_length > owner._config.max_body_bytes:
                    self._send_json(413, {"error": "Payload too large"})
                    return

                try:
                    raw_body = self.rfile.read(content_length)
                except TimeoutError:
                    self._send_json(408, {"error": "Request body read timed out"})
                    return
                except OSError:
                    return
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._send_json(400, {"error": f"Invalid JSON payload: {exc}"})
                    return

                try:
                    events, skipped_stale = source.parse_payload(payload)
                except MappingError as exc:
                    self._send_json(400, {"error": f"Event mapping error: {exc}"})
                    return

                try:
                    summary = owner._on_events(source, events)
                except Exception:  # pragma: no cover - defensive 24/7 guard
                    LOGGER.exception("Unhandled error processing webhook for source=%s", source_id)
                    self._send_json(500, {"error": "Internal dispatch error"})
                    return

                status_code = 200 if summary.failed == 0 else 502
                self._send_json(
                    status_code,
                    {
                        "status": "ok" if summary.failed == 0 else "partial_or_failed",
                        "source_id": source_id,
                        "received": summary.received + skipped_stale,
                        "delivered": summary.delivered,
                        "failed": summary.failed,
                        "skipped_duplicate": summary.skipped_duplicate,
                        "skipped_stale": skipped_stale + summary.skipped_stale,
                    },
                )

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                LOGGER.debug("Webhook HTTP: " + format, *args)

        self._httpd = ThreadingHTTPServer(
            (self._config.host, self._config.port),
            _WebhookHandler,
        )
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="notifierbot-webhook-server",
            daemon=True,
        )
        self._thread.start()
        LOGGER.info(
            "Webhook receiver listening on http://%s:%d (%d source(s))",
            self._config.host,
            self.bound_port,
            len(self._sources),
        )

    def stop(self) -> None:
        if self._httpd is None:
            return
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        httpd.shutdown()
        httpd.server_close()
        if thread is not None:
            thread.join(timeout=3.0)
