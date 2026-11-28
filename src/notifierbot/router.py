"""Generic event router supporting glob matching, raw-payload filters, and channel deduplication."""

from __future__ import annotations

import fnmatch
import math
from typing import Any

from notifierbot.config import FilterRuleConfig, RouteConfig
from notifierbot.mapping import extract_dot_path
from notifierbot.models import DispatchPlan, NormalizedEvent


def _strict_equals(left: Any, right: Any) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    return bool(left == right)


def _as_numeric(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def evaluate_filter(rule: FilterRuleConfig, raw: dict[str, Any]) -> bool:
    """Evaluate a single declarative filter rule against an event's raw payload."""
    found, candidate = extract_dot_path(raw, rule.path)
    if not found:
        return False

    op = rule.op
    expected = rule.value

    if op == "==":
        return _strict_equals(candidate, expected)
    if op == "!=":
        return not _strict_equals(candidate, expected)

    if op in (">", ">=", "<", "<="):
        left_num = _as_numeric(candidate)
        right_num = _as_numeric(expected)
        if left_num is None or right_num is None:
            return False
        if op == ">":
            return left_num > right_num
        if op == ">=":
            return left_num >= right_num
        if op == "<":
            return left_num < right_num
        return left_num <= right_num

    if op == "in":
        return any(_strict_equals(candidate, elem) for elem in expected)
    if op == "not_in":
        return not any(_strict_equals(candidate, elem) for elem in expected)

    if op == "contains":
        if isinstance(candidate, str) and isinstance(expected, str):
            return expected in candidate
        if isinstance(candidate, list):
            return any(_strict_equals(elem, expected) for elem in candidate)
        if isinstance(candidate, dict):
            try:
                return expected in candidate
            except TypeError:
                return False
        return False

    return False


def _matches_any_pattern(value: str, patterns: tuple[str, ...]) -> bool:
    return any(pattern == "*" or fnmatch.fnmatchcase(value, pattern) for pattern in patterns)


class Router:
    """Matches NormalizedEvent instances against configured routes and deduplicates targets."""

    def __init__(self, routes: tuple[RouteConfig, ...]) -> None:
        self._routes = routes

    @property
    def routes(self) -> tuple[RouteConfig, ...]:
        return self._routes

    def route_matches(self, route: RouteConfig, event: NormalizedEvent) -> bool:
        """Return True if a single route matches the given event."""
        if not route.enabled:
            return False
        if route.source_id != event.source_id:
            return False
        if not _matches_any_pattern(event.group_key, route.group_keys):
            return False
        if not _matches_any_pattern(event.tag, route.tags):
            return False
        return all(evaluate_filter(rule, event.raw) for rule in route.filters)

    def resolve(self, event: NormalizedEvent) -> tuple[DispatchPlan, ...]:
        """Resolve all deduplicated channel dispatch plans for an event."""
        channel_order: list[str] = []
        mentions_by_channel: dict[str, list[str]] = {}
        routes_by_channel: dict[str, list[str]] = {}

        for route in self._routes:
            if not self.route_matches(route, event):
                continue
            for channel_id in route.channel_ids:
                if channel_id not in routes_by_channel:
                    channel_order.append(channel_id)
                    mentions_by_channel[channel_id] = []
                    routes_by_channel[channel_id] = []
                routes_by_channel[channel_id].append(route.id)
                mention = route.mention.strip()
                if mention and mention not in mentions_by_channel[channel_id]:
                    mentions_by_channel[channel_id].append(mention)

        return tuple(
            DispatchPlan(
                channel_id=ch_id,
                mention=" ".join(mentions_by_channel[ch_id]),
                matched_route_ids=tuple(routes_by_channel[ch_id]),
            )
            for ch_id in channel_order
        )
