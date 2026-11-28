"""Stdout console notification channel for demos, development, and dry-runs."""

from __future__ import annotations

import json
import sys
from typing import TextIO

from notifierbot.channels.base import BaseChannel
from notifierbot.config import ConsoleChannelConfig
from notifierbot.models import DeliveryResult, NormalizedEvent


class ConsoleChannel(BaseChannel):
    """Formats and writes normalized notifications cleanly to stdout."""

    def __init__(
        self,
        config: ConsoleChannelConfig,
        *,
        stream: TextIO | None = None,
    ) -> None:
        super().__init__(config)
        self._console_cfg = config
        self._stream = stream

    def format_event(
        self,
        event: NormalizedEvent,
        *,
        mention: str = "",
        dry_run: bool = False,
    ) -> str:
        prefix = "[DRY-RUN] " if dry_run else ""
        lines = [
            f"{prefix}[{event.timestamp_utc}] [{event.tag}] "
            f"[{event.source_id}/{event.group_key}] {event.title} (#{event.event_id})"
        ]
        if mention.strip():
            lines.append(f"  Mention: {mention.strip()}")
        if event.summary:
            lines.append(f"  Summary: {event.summary}")
        if event.link_url:
            lines.append(f"  Link: {event.link_url}")
        if self._console_cfg.show_fields and event.fields:
            for item in event.fields:
                lines.append(f"  - {item.name}: {item.value}")
        if self._console_cfg.include_raw and event.raw:
            raw_str = json.dumps(event.raw, separators=(",", ":"), ensure_ascii=False)
            lines.append(f"  Raw: {raw_str}")
        return "\n".join(lines) + "\n"

    def send(
        self,
        event: NormalizedEvent,
        *,
        mention: str = "",
        dry_run: bool = False,
    ) -> DeliveryResult:
        output = self.format_event(event, mention=mention, dry_run=dry_run)
        stream = self._stream if self._stream is not None else sys.stdout
        stream.write(output)
        stream.flush()
        return DeliveryResult(
            channel_id=self.channel_id,
            event_id=event.event_id,
            ok=True,
            status_code=None,
            attempts=1,
            skipped=dry_run,
        )
