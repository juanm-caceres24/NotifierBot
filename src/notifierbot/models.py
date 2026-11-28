"""Core domain-agnostic data models for NotifierBot."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EventField:
    """A single formatted key/value field attached to a NormalizedEvent."""

    name: str
    value: str
    inline: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "inline": self.inline,
        }


@dataclass(frozen=True)
class NormalizedEvent:
    """Domain-agnostic normalized event produced by any source."""

    source_id: str
    event_id: str
    group_key: str
    tag: str
    timestamp_utc: str
    timestamp_epoch_ms: int
    title: str
    summary: str
    color_hex: str
    fields: tuple[EventField, ...] = ()
    link_url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, include_raw: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source_id": self.source_id,
            "event_id": self.event_id,
            "group_key": self.group_key,
            "tag": self.tag,
            "timestamp_utc": self.timestamp_utc,
            "timestamp_epoch_ms": self.timestamp_epoch_ms,
            "title": self.title,
            "summary": self.summary,
            "color_hex": self.color_hex,
            "fields": [f.to_dict() for f in self.fields],
            "link_url": self.link_url,
        }
        if include_raw:
            data["raw"] = self.raw
        return data


@dataclass(frozen=True)
class DispatchPlan:
    """Deduplicated delivery target resolved by the Router for one channel."""

    channel_id: str
    mention: str
    matched_route_ids: tuple[str, ...]


@dataclass(frozen=True)
class DeliveryResult:
    """Outcome of delivering a NormalizedEvent to a single channel."""

    channel_id: str
    event_id: str
    ok: bool
    status_code: int | None = None
    attempts: int = 1
    error: str = ""
    skipped: bool = False
