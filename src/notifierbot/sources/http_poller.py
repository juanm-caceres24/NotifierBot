"""Generic HTTP/HTTPS JSON polling source with incremental cursors and optional HTTP ack."""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from notifierbot import __version__
from notifierbot.config import HttpJsonPollerSourceConfig
from notifierbot.mapping import (
    MappingError,
    extract_items_from_payload,
    map_raw_item_to_event,
    render_template,
    utc_now_ms_and_iso,
)
from notifierbot.models import NormalizedEvent
from notifierbot.security import (
    SecretResolutionError,
    mask_url,
    resolve_auth_header,
    sanitize_text,
)
from notifierbot.sources.base import BaseSource, PollBatch, SourceError
from notifierbot.state import StateStore, advance_cursor

LOGGER = logging.getLogger("notifierbot.sources.http_poller")
DEFAULT_USER_AGENT = f"NotifierBot/{__version__} (+https://github.com/)"


def _merge_headers_case_insensitive(
    defaults: dict[str, str],
    overrides: dict[str, str],
) -> dict[str, str]:
    override_keys_lower = {k.lower() for k in overrides}
    merged = {k: v for k, v in defaults.items() if k.lower() not in override_keys_lower}
    merged.update(overrides)
    return merged


def _build_request_url(
    base_url: str,
    query_params: dict[str, str],
    cursor_param: str,
    cursor_value: str,
) -> str:
    parts = urlsplit(base_url)
    merged: dict[str, str] = dict(parse_qsl(parts.query, keep_blank_values=True))
    merged.update(query_params)
    if cursor_param and cursor_value:
        merged[cursor_param] = cursor_value
    new_query = urlencode(merged)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, ""))


class HttpJsonPollerSource(BaseSource):
    """Polls any JSON REST endpoint and maps items into NormalizedEvent instances."""

    def __init__(self, config: HttpJsonPollerSourceConfig) -> None:
        super().__init__(config)
        self._poller_cfg = config

    @property
    def poll_interval_sec(self) -> float:
        return self._poller_cfg.poll_interval_sec

    def should_ack(self) -> bool:
        return self._poller_cfg.ack.enabled

    def _fetch_json(self, url: str) -> object:
        headers = _merge_headers_case_insensitive(
            {
                "Accept": "application/json",
                "User-Agent": DEFAULT_USER_AGENT,
            },
            self._poller_cfg.headers,
        )
        secrets: list[str] = []
        try:
            auth = resolve_auth_header(
                self._poller_cfg.auth_header,
                self._poller_cfg.auth_token_env,
                self._poller_cfg.auth_scheme,
                label=f"source '{self.source_id}'",
            )
        except SecretResolutionError as exc:
            raise SourceError(str(exc)) from exc

        if auth is not None:
            headers = _merge_headers_case_insensitive(headers, {auth[0]: auth[1]})
            secrets.append(auth[1])
            raw_token = os.environ.get(self._poller_cfg.auth_token_env, "").strip()
            if raw_token and raw_token not in secrets:
                secrets.append(raw_token)

        data = b"" if self._poller_cfg.method == "POST" else None
        req = urllib.request.Request(
            url,
            data=data,
            method=self._poller_cfg.method,
            headers=headers,
        )
        masked = mask_url(url)
        try:
            with urllib.request.urlopen(req, timeout=self._poller_cfg.timeout_sec) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            raise SourceError(
                sanitize_text(
                    f"HTTP {exc.code} polling source '{self.source_id}' ({masked}): {exc.reason}",
                    secrets=secrets,
                )
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SourceError(
                sanitize_text(
                    f"Network error polling source '{self.source_id}' ({masked}): {exc}",
                    secrets=secrets,
                )
            ) from exc

        try:
            return json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourceError(
                f"Invalid JSON response from source '{self.source_id}' ({masked}): {exc}"
            ) from exc

    def poll(
        self,
        state: StateStore,
        *,
        now_ms: int | None = None,
        dry_run: bool = False,
    ) -> PollBatch:
        effective_now_ms, _ = utc_now_ms_and_iso(now_ms)
        current_cursor = state.get_cursor(self.source_id) or self._poller_cfg.cursor_initial
        request_url = _build_request_url(
            self._poller_cfg.url,
            self._poller_cfg.query_params,
            self._poller_cfg.cursor_param,
            current_cursor,
        )
        payload = self._fetch_json(request_url)

        try:
            raw_items = extract_items_from_payload(payload, self._poller_cfg.event_mapping.items_path)
        except MappingError as exc:
            raise SourceError(
                f"Failed to extract items for source '{self.source_id}': {exc}"
            ) from exc

        mapped: list[NormalizedEvent] = []
        for item in raw_items:
            try:
                ev = map_raw_item_to_event(
                    self.source_id,
                    item,
                    self._poller_cfg.event_mapping,
                    now_ms=effective_now_ms,
                    allow_generated_id=False,
                )
                mapped.append(ev)
            except MappingError as exc:
                LOGGER.warning("Skipping malformed item in source=%s: %s", self.source_id, exc)

        if self._poller_cfg.order == "desc":
            mapped.reverse()

        # First-run backlog suppression to prevent startup notification floods
        if self._poller_cfg.skip_existing_on_first_run and not state.is_initialized(self.source_id):
            if not dry_run:
                if mapped:
                    for ev in mapped:
                        state.record_sent(self.source_id, ev.event_id, cursor=ev.event_id)
                else:
                    state.mark_initialized(self.source_id, last_cursor=current_cursor)
                state.save()
            LOGGER.info(
                "Source '%s' initialized on first run: skipped %d existing event(s)",
                self.source_id,
                len(mapped),
            )
            return PollBatch(events=(), skipped_initial=len(mapped))

        if not dry_run and not state.is_initialized(self.source_id):
            state.mark_initialized(self.source_id, last_cursor=current_cursor)
            state.save()

        ready: list[NormalizedEvent] = []
        skipped_dup = 0
        skipped_stale = 0
        state_dirty = False
        trailing_cursor = ""
        max_age_ms = self._poller_cfg.max_event_age_sec * 1000

        for ev in mapped:
            if state.has_sent(self.source_id, ev.event_id):
                skipped_dup += 1
                if not ready:
                    if not dry_run:
                        state.record_cursor(self.source_id, ev.event_id)
                        state_dirty = True
                else:
                    trailing_cursor = advance_cursor(trailing_cursor, ev.event_id)
                continue

            if max_age_ms > 0 and (effective_now_ms - ev.timestamp_epoch_ms) > max_age_ms:
                skipped_stale += 1
                if not dry_run:
                    cursor_for_stale = ev.event_id if not ready else ""
                    state.record_sent(self.source_id, ev.event_id, cursor=cursor_for_stale)
                    state_dirty = True
                if ready:
                    trailing_cursor = advance_cursor(trailing_cursor, ev.event_id)
                continue

            ready.append(ev)
            trailing_cursor = ""

        if state_dirty and not dry_run:
            state.save()

        return PollBatch(
            events=tuple(ready),
            skipped_stale=skipped_stale,
            skipped_duplicate=skipped_dup,
            trailing_cursor=trailing_cursor,
        )

    def acknowledge(self, event: NormalizedEvent) -> bool:
        ack_cfg = self._poller_cfg.ack
        if not ack_cfg.enabled:
            return False

        builtins = {
            "id": event.event_id,
            "event_id": event.event_id,
            "source_id": self.source_id,
            "group_key": event.group_key,
            "tag": event.tag,
        }
        url = render_template(ack_cfg.url_template, event.raw, builtins).strip()
        try:
            parsed = urlsplit(url)
        except ValueError:
            parsed = None
        if parsed is None or parsed.scheme not in ("http", "https") or not parsed.netloc:
            LOGGER.warning(
                "Invalid rendered ack URL for source=%s event=%s",
                self.source_id,
                event.event_id,
            )
            return False

        headers = _merge_headers_case_insensitive(
            {"User-Agent": DEFAULT_USER_AGENT},
            ack_cfg.headers,
        )
        secrets: list[str] = []
        try:
            auth = resolve_auth_header(
                ack_cfg.auth_header,
                ack_cfg.auth_token_env,
                ack_cfg.auth_scheme,
                label=f"ack for source '{self.source_id}'",
            )
        except SecretResolutionError as exc:
            LOGGER.warning("Ack auth resolution failed for source=%s: %s", self.source_id, exc)
            return False

        if auth is not None:
            headers = _merge_headers_case_insensitive(headers, {auth[0]: auth[1]})
            secrets.append(auth[1])
            raw_token = os.environ.get(ack_cfg.auth_token_env, "").strip()
            if raw_token and raw_token not in secrets:
                secrets.append(raw_token)

        data = b"" if ack_cfg.method in ("POST", "PUT", "PATCH") else None
        req = urllib.request.Request(
            url,
            data=data,
            method=ack_cfg.method,
            headers=headers,
        )
        masked = mask_url(url)
        try:
            with urllib.request.urlopen(req, timeout=ack_cfg.timeout_sec) as resp:
                ok = 200 <= int(resp.status) < 300
                if not ok:
                    LOGGER.warning(
                        "Ack returned unexpected HTTP %s for source=%s event=%s (%s)",
                        resp.status,
                        self.source_id,
                        event.event_id,
                        masked,
                    )
                return ok
        except urllib.error.HTTPError as exc:
            LOGGER.warning(
                "%s",
                sanitize_text(
                    f"Ack HTTP {exc.code} for source={self.source_id} event={event.event_id} ({masked})",
                    secrets=secrets,
                ),
            )
            return False
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            LOGGER.warning(
                "%s",
                sanitize_text(
                    f"Ack network error for source={self.source_id} event={event.event_id} ({masked}): {exc}",
                    secrets=secrets,
                ),
            )
            return False
