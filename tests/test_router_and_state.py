"""Tests for Router matching/filtering/deduplication and atomic StateStore persistence."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from notifierbot.config import FilterRuleConfig, RouteConfig
from notifierbot.models import NormalizedEvent
from notifierbot.router import Router, evaluate_filter
from notifierbot.state import StateStore, advance_cursor


def _make_event(
    *,
    source_id: str = "api_events",
    event_id: str = "10",
    group_key: str = "svc_alpha",
    tag: str = "ERROR",
    raw: dict | None = None,
) -> NormalizedEvent:
    return NormalizedEvent(
        source_id=source_id,
        event_id=event_id,
        group_key=group_key,
        tag=tag,
        timestamp_utc="2025-01-01T00:00:00Z",
        timestamp_epoch_ms=1735689600000,
        title="Test event",
        summary="Summary",
        color_hex="#EF4444",
        raw=raw if raw is not None else {},
    )


class TestRouter(unittest.TestCase):
    def test_evaluate_filter_operators_and_bool_strictness(self) -> None:
        raw = {
            "score": 0.75,
            "flag": True,
            "host": "prod-eu-01",
            "labels": ["critical", "db"],
            "nested": {"retries": 3},
        }
        self.assertTrue(evaluate_filter(FilterRuleConfig("score", ">=", 0.75), raw))
        self.assertFalse(evaluate_filter(FilterRuleConfig("score", ">", 0.75), raw))
        self.assertTrue(evaluate_filter(FilterRuleConfig("nested.retries", "<=", 3), raw))
        self.assertTrue(evaluate_filter(FilterRuleConfig("host", "contains", "prod-eu"), raw))
        self.assertTrue(evaluate_filter(FilterRuleConfig("labels", "contains", "db"), raw))
        self.assertTrue(evaluate_filter(FilterRuleConfig("host", "in", ["prod-eu-01", "prod-us-01"]), raw))
        self.assertTrue(evaluate_filter(FilterRuleConfig("host", "not_in", ["dev-01"]), raw))
        self.assertTrue(evaluate_filter(FilterRuleConfig("flag", "==", True), raw))

        # Booleans must never pass numeric comparisons or equal integer 1
        self.assertFalse(evaluate_filter(FilterRuleConfig("flag", ">=", 1), raw))
        self.assertFalse(evaluate_filter(FilterRuleConfig("flag", "==", 1), raw))
        self.assertTrue(evaluate_filter(FilterRuleConfig("flag", "!=", 1), raw))
        self.assertFalse(evaluate_filter(FilterRuleConfig("missing.field", "==", 0), raw))

    def test_router_glob_matching_and_per_channel_deduplication(self) -> None:
        routes = (
            RouteConfig(
                id="r_all_svc",
                enabled=True,
                source_id="api_events",
                group_keys=("svc_*",),
                tags=("ERROR", "CRITICAL"),
                filters=(FilterRuleConfig("score", ">=", 0.5),),
                channel_ids=("ch_ops", "ch_console"),
                mention="<@&111>",
            ),
            RouteConfig(
                id="r_alpha_only",
                enabled=True,
                source_id="api_events",
                group_keys=("svc_alpha",),
                tags=("*",),
                filters=(),
                channel_ids=("ch_ops", "ch_alpha"),
                mention="<@&222>",
            ),
            RouteConfig(
                id="r_disabled",
                enabled=False,
                source_id="api_events",
                group_keys=("*",),
                tags=("*",),
                filters=(),
                channel_ids=("ch_disabled",),
                mention="",
            ),
        )
        router = Router(routes)
        ev = _make_event(raw={"score": 0.8})
        plans = router.resolve(ev)

        self.assertEqual([p.channel_id for p in plans], ["ch_ops", "ch_console", "ch_alpha"])
        ops_plan = plans[0]
        self.assertEqual(ops_plan.matched_route_ids, ("r_all_svc", "r_alpha_only"))
        self.assertEqual(ops_plan.mention, "<@&111> <@&222>")

        # Below filter threshold -> only r_alpha_only matches
        ev_low = _make_event(raw={"score": 0.2})
        plans_low = router.resolve(ev_low)
        self.assertEqual([p.channel_id for p in plans_low], ["ch_ops", "ch_alpha"])
        self.assertEqual(plans_low[0].mention, "<@&222>")


class TestStateStore(unittest.TestCase):
    def test_advance_cursor_numeric_vs_opaque(self) -> None:
        self.assertEqual(advance_cursor("", "9"), "9")
        self.assertEqual(advance_cursor("9", "10"), "10")
        self.assertEqual(advance_cursor("100", "99"), "100")
        self.assertEqual(advance_cursor("tok_a", "tok_b"), "tok_b")

    def test_atomic_persistence_and_bounded_sent_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "data" / "state.json"
            store = StateStore(state_path, max_sent_ids_per_source=3)
            self.assertFalse(store.is_initialized("src1"))

            for idx in range(1, 6):
                store.record_sent("src1", str(idx), cursor=str(idx))
            store.save()

            # No leftover temp files in directory
            files = list(state_path.parent.iterdir())
            self.assertEqual(files, [state_path])

            reloaded = StateStore(state_path, max_sent_ids_per_source=3)
            self.assertTrue(reloaded.is_initialized("src1"))
            self.assertEqual(reloaded.get_cursor("src1"), "5")
            self.assertEqual(reloaded.sent_count("src1"), 3)
            self.assertFalse(reloaded.has_sent("src1", "1"))
            self.assertFalse(reloaded.has_sent("src1", "2"))
            self.assertTrue(reloaded.has_sent("src1", "3"))
            self.assertTrue(reloaded.has_sent("src1", "4"))
            self.assertTrue(reloaded.has_sent("src1", "5"))


if __name__ == "__main__":
    unittest.main()
