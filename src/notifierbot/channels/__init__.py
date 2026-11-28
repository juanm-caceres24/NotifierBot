"""Channel plugin registry (CHANNEL_REGISTRY) and factory."""

from __future__ import annotations

from typing import Any

from notifierbot.channels.base import BaseChannel
from notifierbot.channels.console import ConsoleChannel
from notifierbot.channels.discord_webhook import DiscordWebhookChannel
from notifierbot.config import ChannelConfig

CHANNEL_REGISTRY: dict[str, type[BaseChannel]] = {}


def register_channel(channel_type: str, channel_cls: type[BaseChannel]) -> None:
    """Register a BaseChannel subclass under a configuration type identifier."""
    if not channel_type or not isinstance(channel_type, str):
        raise ValueError("channel_type must be a non-empty string")
    if not issubclass(channel_cls, BaseChannel):
        raise TypeError("channel_cls must inherit from BaseChannel")
    CHANNEL_REGISTRY[channel_type] = channel_cls


def create_channel(config: ChannelConfig, **kwargs: Any) -> BaseChannel:
    """Instantiate a registered channel plugin from its typed ChannelConfig."""
    cls = CHANNEL_REGISTRY.get(config.type)
    if cls is None:
        raise KeyError(f"No channel plugin registered for type '{config.type}'")
    return cls(config, **kwargs)


register_channel("console", ConsoleChannel)
register_channel("discord_webhook", DiscordWebhookChannel)

__all__ = [
    "BaseChannel",
    "CHANNEL_REGISTRY",
    "ConsoleChannel",
    "DiscordWebhookChannel",
    "create_channel",
    "register_channel",
]
