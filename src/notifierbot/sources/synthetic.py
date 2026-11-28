"""Deterministic offline synthetic event source for demos and testing."""

from __future__ import annotations

import random

from notifierbot.config import SyntheticSourceConfig
from notifierbot.mapping import utc_now_ms_and_iso
from notifierbot.models import EventField, NormalizedEvent
from notifierbot.sources.base import BaseSource, PollBatch
from notifierbot.state import StateStore


class SyntheticSource(BaseSource):
    """Emits deterministic domain-agnostic events without network access."""

    def __init__(self, config: SyntheticSourceConfig) -> None:
        super().__init__(config)
        self._syn_cfg = config
        self._dry_seq = 0

    @property
    def poll_interval_sec(self) -> float:
        return self._syn_cfg.poll_interval_sec

    def _starting_sequence(self, state: StateStore, *, dry_run: bool) -> int:
        cursor = state.get_cursor(self.source_id)
        persisted = int(cursor) if cursor.isdigit() else 0
        if dry_run:
            self._dry_seq = max(self._dry_seq, persisted)
            start = self._dry_seq + 1
            self._dry_seq += self._syn_cfg.events_per_poll
            return start
        return persisted + 1

    def poll(
        self,
        state: StateStore,
        *,
        now_ms: int | None = None,
        dry_run: bool = False,
    ) -> PollBatch:
        events: list[NormalizedEvent] = []
        base_ms, _ = utc_now_ms_and_iso(now_ms)
        start_seq = self._starting_sequence(state, dry_run=dry_run)

        for offset in range(self._syn_cfg.events_per_poll):
            seq = start_seq + offset
            rng = random.Random(self._syn_cfg.seed * 1000003 + seq)
            group = self._syn_cfg.groups[(seq - 1) % len(self._syn_cfg.groups)]
            tag = self._syn_cfg.tags[rng.randrange(len(self._syn_cfg.tags))]
            score = round(rng.uniform(0.15, 0.98), 4)
            delta = round(rng.uniform(-0.08, 0.12), 4)
            latency_ms = round(rng.uniform(12.0, 480.0), 2)
            epoch_ms, iso_utc = utc_now_ms_and_iso(base_ms + offset)
            event_id = str(seq)

            if state.has_sent(self.source_id, event_id):
                continue

            raw = {
                "id": seq,
                "group": group,
                "tag": tag,
                "score": score,
                "delta_ratio": delta,
                "latency_ms": latency_ms,
                "message": f"Synthetic check #{seq} on {group} reported status {tag}.",
            }
            color = self._syn_cfg.color_map.get(tag, self._syn_cfg.default_color)
            events.append(
                NormalizedEvent(
                    source_id=self.source_id,
                    event_id=event_id,
                    group_key=group,
                    tag=tag,
                    timestamp_utc=iso_utc,
                    timestamp_epoch_ms=epoch_ms,
                    title=f"[{tag}] {group} — Synthetic event #{seq}",
                    summary=str(raw["message"]),
                    color_hex=color,
                    fields=(
                        EventField(name="Score", value=f"{score * 100.0:.1f}%", inline=True),
                        EventField(name="Delta", value=f"{delta * 100.0:+.2f}%", inline=True),
                        EventField(name="Latency (ms)", value=f"{latency_ms:.2f}", inline=True),
                    ),
                    link_url="",
                    raw=raw,
                )
            )

        return PollBatch(events=tuple(events))
