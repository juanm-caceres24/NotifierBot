"""Discord Webhook notification channel with Embed truncation, rate-limit, and retry handling."""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from notifierbot import __version__
from notifierbot.channels.base import BaseChannel
from notifierbot.config import DiscordWebhookChannelConfig
from notifierbot.mapping import parse_hex_color, render_template
from notifierbot.models import DeliveryResult, NormalizedEvent
from notifierbot.security import (
    SecretResolutionError,
    mask_url,
    resolve_secret_value,
    sanitize_text,
)

LOGGER = logging.getLogger("notifierbot.channels.discord")

# Official Discord Webhook & Embed limits
MAX_CONTENT_LEN = 2000
MAX_TITLE_LEN = 256
MAX_DESCRIPTION_LEN = 4096
MAX_FIELDS = 25
MAX_FIELD_NAME_LEN = 256
MAX_FIELD_VALUE_LEN = 1024
MAX_FOOTER_LEN = 2048
MAX_EMBED_TOTAL_CHARS = 6000

DEFAULT_USER_AGENT = f"NotifierBot/{__version__} (+https://github.com/)"


def truncate_text(text: str, max_len: int) -> str:
    """Safely truncate text to at most max_len characters."""
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def embed_total_chars(embed: dict[str, Any]) -> int:
    """Calculate Discord's total character count across all text sections of an Embed."""
    total = len(embed.get("title", "")) + len(embed.get("description", ""))
    footer = embed.get("footer")
    if isinstance(footer, dict):
        total += len(footer.get("text", ""))
    author = embed.get("author")
    if isinstance(author, dict):
        total += len(author.get("name", ""))
    for field in embed.get("fields", []):
        total += len(field.get("name", "")) + len(field.get("value", ""))
    return total


def build_discord_payload(
    event: NormalizedEvent,
    config: DiscordWebhookChannelConfig,
    *,
    mention: str = "",
) -> dict[str, Any]:
    """Build a strictly limit-compliant Discord Webhook JSON payload."""
    title = truncate_text(event.title.strip() or f"{event.source_id} — {event.tag}", MAX_TITLE_LEN)
    description = truncate_text(event.summary.strip(), MAX_DESCRIPTION_LEN)

    builtins = {
        "source_id": event.source_id,
        "event_id": event.event_id,
        "group_key": event.group_key,
        "tag": event.tag,
        "timestamp_utc": event.timestamp_utc,
    }
    footer_text = ""
    if config.footer_template:
        footer_text = truncate_text(
            render_template(config.footer_template, event.raw, builtins).strip(),
            MAX_FOOTER_LEN,
        )

    fields: list[dict[str, Any]] = []
    for item in event.fields[:MAX_FIELDS]:
        name = truncate_text(item.name.strip(), MAX_FIELD_NAME_LEN)
        value = truncate_text(item.value.strip(), MAX_FIELD_VALUE_LEN)
        if not name or not value:
            continue
        fields.append({"name": name, "value": value, "inline": bool(item.inline)})

    # Enforce Discord's 6,000 total character budget across the entire embed
    total = (
        len(title)
        + len(description)
        + len(footer_text)
        + sum(len(f["name"]) + len(f["value"]) for f in fields)
    )

    if total > MAX_EMBED_TOTAL_CHARS and description:
        excess = total - MAX_EMBED_TOTAL_CHARS
        new_desc_len = max(0, len(description) - excess)
        description = truncate_text(description, new_desc_len)
        total = (
            len(title)
            + len(description)
            + len(footer_text)
            + sum(len(f["name"]) + len(f["value"]) for f in fields)
        )

    while total > MAX_EMBED_TOTAL_CHARS and fields:
        excess = total - MAX_EMBED_TOTAL_CHARS
        last = fields[-1]
        if len(last["value"]) > excess + 4:
            last["value"] = truncate_text(last["value"], len(last["value"]) - excess)
        else:
            fields.pop()
        total = (
            len(title)
            + len(description)
            + len(footer_text)
            + sum(len(f["name"]) + len(f["value"]) for f in fields)
        )

    if total > MAX_EMBED_TOTAL_CHARS and footer_text:
        excess = total - MAX_EMBED_TOTAL_CHARS
        footer_text = truncate_text(footer_text, max(0, len(footer_text) - excess))
        total = len(title) + len(description) + len(footer_text)

    if total > MAX_EMBED_TOTAL_CHARS and title:
        excess = total - MAX_EMBED_TOTAL_CHARS
        title = truncate_text(title, max(1, len(title) - excess))

    embed: dict[str, Any] = {
        "title": title,
        "color": parse_hex_color(event.color_hex),
        "timestamp": event.timestamp_utc,
    }
    if description:
        embed["description"] = description
    if event.link_url:
        embed["url"] = event.link_url
    if fields:
        embed["fields"] = fields
    if footer_text:
        embed["footer"] = {"text": footer_text}

    payload: dict[str, Any] = {"embeds": [embed]}
    if config.username:
        payload["username"] = config.username
    if config.avatar_url:
        payload["avatar_url"] = config.avatar_url
    cleaned_mention = mention.strip()
    if cleaned_mention:
        payload["content"] = truncate_text(cleaned_mention, MAX_CONTENT_LEN)
    return payload


def _extract_retry_after(headers: Any, body_bytes: bytes, fallback: float) -> float:
    """Parse retry_after from Discord 429 JSON response or Retry-After header."""
    if body_bytes:
        try:
            parsed = json.loads(body_bytes.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                val = parsed.get("retry_after")
                if not isinstance(val, bool) and isinstance(val, (int, float)) and val >= 0:
                    return float(val)
        except json.JSONDecodeError:
            pass
    if headers is not None:
        raw_hdr = headers.get("Retry-After") or headers.get("retry-after")
        if raw_hdr is not None:
            try:
                parsed_hdr = float(str(raw_hdr).strip())
                if parsed_hdr >= 0:
                    return parsed_hdr
            except ValueError:
                pass
    return fallback


class DiscordWebhookChannel(BaseChannel):
    """Sends structured Discord Embed notifications via incoming Discord Webhooks."""

    def __init__(
        self,
        config: DiscordWebhookChannelConfig,
        *,
        sleep_fn: Callable[[float], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        super().__init__(config)
        self._discord_cfg = config
        self._stop_event = stop_event
        self._sleep_fn = sleep_fn

    def _wait_retry(self, seconds: float) -> bool:
        """Sleep for retry delay; return False if interrupted by stop_event."""
        if seconds <= 0:
            return not (self._stop_event is not None and self._stop_event.is_set())
        if self._sleep_fn is not None:
            self._sleep_fn(seconds)
            return not (self._stop_event is not None and self._stop_event.is_set())
        if self._stop_event is not None:
            interrupted = self._stop_event.wait(seconds)
            return not interrupted
        time.sleep(seconds)
        return True

    def _resolve_webhook_url(self) -> str:
        return resolve_secret_value(
            self._discord_cfg.webhook_url_env,
            self._discord_cfg.webhook_url,
            label=f"discord_webhook channel '{self.channel_id}'",
        )

    def validate_runtime(self) -> None:
        self._resolve_webhook_url()

    def send(
        self,
        event: NormalizedEvent,
        *,
        mention: str = "",
        dry_run: bool = False,
    ) -> DeliveryResult:
        payload = build_discord_payload(event, self._discord_cfg, mention=mention)
        if dry_run:
            LOGGER.info(
                "[DRY-RUN] channel=%s event=%s title=%r",
                self.channel_id,
                event.event_id,
                payload["embeds"][0]["title"],
            )
            return DeliveryResult(
                channel_id=self.channel_id,
                event_id=event.event_id,
                ok=True,
                status_code=None,
                attempts=1,
                skipped=True,
            )

        try:
            webhook_url = self._resolve_webhook_url()
        except SecretResolutionError as exc:
            return DeliveryResult(
                channel_id=self.channel_id,
                event_id=event.event_id,
                ok=False,
                status_code=None,
                attempts=0,
                error=str(exc),
            )

        masked = mask_url(webhook_url)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        max_attempts = self._discord_cfg.max_retries + 1
        last_status: int | None = None
        last_error = ""

        attempts_made = 0
        for attempt in range(1, max_attempts + 1):
            attempts_made = attempt
            req = urllib.request.Request(
                webhook_url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": DEFAULT_USER_AGENT,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=self._discord_cfg.timeout_sec) as resp:
                    status = int(resp.status)
                    if 200 <= status < 300:
                        return DeliveryResult(
                            channel_id=self.channel_id,
                            event_id=event.event_id,
                            ok=True,
                            status_code=status,
                            attempts=attempt,
                        )
                    last_status = status
                    last_error = f"Unexpected HTTP status {status} from {masked}"
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                last_status = status
                err_body = b""
                try:
                    err_body = exc.read()
                except OSError:
                    pass
                err_snippet = sanitize_text(
                    err_body.decode("utf-8", errors="replace").strip()[:300],
                    secrets=[webhook_url],
                )
                last_error = f"HTTP {status} from {masked}: {err_snippet or exc.reason}"

                if status == 429:
                    if attempt < max_attempts:
                        wait_sec = _extract_retry_after(
                            exc.headers,
                            err_body,
                            self._discord_cfg.retry_backoff_sec,
                        )
                        clamped = min(
                            max(wait_sec, 0.0),
                            self._discord_cfg.rate_limit_max_wait_sec,
                        )
                        LOGGER.warning(
                            "Rate limited (429) on channel=%s (%s); waiting %.2fs (attempt %d/%d)",
                            self.channel_id,
                            masked,
                            clamped,
                            attempt,
                            max_attempts,
                        )
                        if not self._wait_retry(clamped):
                            last_error = "Delivery interrupted by shutdown during rate-limit wait"
                            break
                        continue
                    break

                if 500 <= status < 600:
                    if attempt < max_attempts:
                        backoff = min(
                            self._discord_cfg.retry_backoff_sec * (2 ** (attempt - 1)),
                            self._discord_cfg.rate_limit_max_wait_sec,
                        )
                        LOGGER.warning(
                            "Server error (%d) on channel=%s (%s); retrying in %.2fs (attempt %d/%d)",
                            status,
                            self.channel_id,
                            masked,
                            backoff,
                            attempt,
                            max_attempts,
                        )
                        if not self._wait_retry(backoff):
                            last_error = "Delivery interrupted by shutdown during retry backoff"
                            break
                        continue
                    break

                # Non-retryable 4xx error
                LOGGER.error("Permanent HTTP %d error on channel=%s (%s)", status, self.channel_id, masked)
                return DeliveryResult(
                    channel_id=self.channel_id,
                    event_id=event.event_id,
                    ok=False,
                    status_code=status,
                    attempts=attempt,
                    error=last_error,
                )
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_status = None
                last_error = sanitize_text(
                    f"Network error sending to {masked}: {exc}",
                    secrets=[webhook_url],
                )
                if attempt < max_attempts:
                    backoff = min(
                        self._discord_cfg.retry_backoff_sec * (2 ** (attempt - 1)),
                        self._discord_cfg.rate_limit_max_wait_sec,
                    )
                    LOGGER.warning(
                        "Transient error on channel=%s (%s); retrying in %.2fs (attempt %d/%d)",
                        self.channel_id,
                        masked,
                        backoff,
                        attempt,
                        max_attempts,
                    )
                    if not self._wait_retry(backoff):
                        last_error = "Delivery interrupted by shutdown during retry backoff"
                        break
                    continue
                break

        return DeliveryResult(
            channel_id=self.channel_id,
            event_id=event.event_id,
            ok=False,
            status_code=last_status,
            attempts=attempts_made,
            error=sanitize_text(last_error, secrets=[webhook_url]),
        )
