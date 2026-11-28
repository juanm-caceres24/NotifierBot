"""Source plugin registry (SOURCE_REGISTRY) and factory."""

from __future__ import annotations

from typing import Any

from notifierbot.config import SourceConfig
from notifierbot.sources.base import BaseSource, PollBatch, SourceError
from notifierbot.sources.http_poller import HttpJsonPollerSource
from notifierbot.sources.synthetic import SyntheticSource
from notifierbot.sources.webhook_receiver import (
    HttpWebhookReceiverSource,
    WebhookDispatchSummary,
    WebhookServer,
)

SOURCE_REGISTRY: dict[str, type[BaseSource]] = {}


def register_source(source_type: str, source_cls: type[BaseSource]) -> None:
    """Register a BaseSource subclass under a configuration type identifier."""
    if not source_type or not isinstance(source_type, str):
        raise ValueError("source_type must be a non-empty string")
    if not issubclass(source_cls, BaseSource):
        raise TypeError("source_cls must inherit from BaseSource")
    SOURCE_REGISTRY[source_type] = source_cls


def create_source(config: SourceConfig, **kwargs: Any) -> BaseSource:
    """Instantiate a registered source plugin from its typed SourceConfig."""
    cls = SOURCE_REGISTRY.get(config.type)
    if cls is None:
        raise KeyError(f"No source plugin registered for type '{config.type}'")
    return cls(config, **kwargs)


register_source("http_json_poller", HttpJsonPollerSource)
register_source("http_webhook_receiver", HttpWebhookReceiverSource)
register_source("synthetic", SyntheticSource)

__all__ = [
    "BaseSource",
    "HttpJsonPollerSource",
    "HttpWebhookReceiverSource",
    "PollBatch",
    "SOURCE_REGISTRY",
    "SourceError",
    "SyntheticSource",
    "WebhookDispatchSummary",
    "WebhookServer",
    "create_source",
    "register_source",
]
