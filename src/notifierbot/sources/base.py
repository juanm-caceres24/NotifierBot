"""Abstract base contract for NotifierBot event sources."""

from __future__ import annotations

from abc import ABC
from dataclasses import dataclass

from notifierbot.config import SourceConfig
from notifierbot.models import NormalizedEvent
from notifierbot.state import StateStore


class SourceError(RuntimeError):
    """Raised when a source encounters a transient fetch or processing error."""


@dataclass(frozen=True)
class PollBatch:
    """Result returned by a single pull-source poll cycle."""

    events: tuple[NormalizedEvent, ...] = ()
    skipped_initial: int = 0
    skipped_stale: int = 0
    skipped_duplicate: int = 0
    trailing_cursor: str = ""


class BaseSource(ABC):
    """Plugin interface implemented by every event source."""

    def __init__(self, config: SourceConfig) -> None:
        self._config = config

    @property
    def config(self) -> SourceConfig:
        return self._config

    @property
    def source_id(self) -> str:
        return self._config.id

    @property
    def is_push(self) -> bool:
        return False

    @property
    def poll_interval_sec(self) -> float | None:
        return None

    def poll(
        self,
        state: StateStore,
        *,
        now_ms: int | None = None,
        dry_run: bool = False,
    ) -> PollBatch:
        """Fetch new events from a pull-based source."""
        return PollBatch()

    def should_ack(self) -> bool:
        """Return True when post-delivery acknowledgment is enabled for this source."""
        return False

    def acknowledge(self, event: NormalizedEvent) -> bool:
        """Optionally acknowledge an event after all target channels succeeded."""
        return False
