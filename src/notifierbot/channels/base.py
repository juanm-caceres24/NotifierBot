"""Abstract base contract for NotifierBot delivery channels."""

from __future__ import annotations

from abc import ABC, abstractmethod

from notifierbot.config import ChannelConfig
from notifierbot.models import DeliveryResult, NormalizedEvent


class BaseChannel(ABC):
    """Plugin interface implemented by every outbound notification channel."""

    def __init__(self, config: ChannelConfig) -> None:
        self._config = config

    @property
    def config(self) -> ChannelConfig:
        return self._config

    @property
    def channel_id(self) -> str:
        return self._config.id

    def validate_runtime(self) -> None:
        """Optional startup check (e.g., verifying required environment variables)."""

    @abstractmethod
    def send(
        self,
        event: NormalizedEvent,
        *,
        mention: str = "",
        dry_run: bool = False,
    ) -> DeliveryResult:
        """Deliver a single NormalizedEvent to this channel."""
