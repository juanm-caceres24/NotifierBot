"""24/7 resilient notification runtime orchestrator."""

from __future__ import annotations

import logging
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from notifierbot import __version__
from notifierbot.channels import BaseChannel, create_channel
from notifierbot.config import NotifierConfig
from notifierbot.mapping import utc_now_ms_and_iso
from notifierbot.models import DeliveryResult, EventField, NormalizedEvent
from notifierbot.router import Router
from notifierbot.sources import (
    BaseSource,
    HttpWebhookReceiverSource,
    SourceError,
    WebhookDispatchSummary,
    WebhookServer,
    create_source,
)
from notifierbot.state import StateStore

LOGGER = logging.getLogger("notifierbot.runtime")


@dataclass
class CycleStats:
    """Counters aggregated during one poll cycle."""

    polled_sources: int = 0
    source_errors: int = 0
    events_processed: int = 0
    deliveries_ok: int = 0
    deliveries_failed: int = 0
    acks_ok: int = 0
    acks_failed: int = 0
    skipped_initial: int = 0
    skipped_duplicate: int = 0
    skipped_stale: int = 0
    unmatched_events: int = 0


class NotifierRunner:
    """Coordinates sources, routing, channel delivery, atomic state, and webhook serving."""

    def __init__(
        self,
        config: NotifierConfig,
        *,
        channel_kwargs: dict[str, dict[str, Any]] | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        now_ms_fn: Callable[[], int] | None = None,
    ) -> None:
        self._config = config
        self._clock = clock_fn
        self._now_ms_fn = now_ms_fn
        self._lock = threading.RLock()
        self._stop_event = threading.Event()

        self._state = StateStore(
            config.runtime.state_path,
            max_sent_ids_per_source=config.runtime.max_sent_ids_per_source,
        )
        self._router = Router(config.routes)

        ch_kw = channel_kwargs or {}
        self._channels: dict[str, BaseChannel] = {}
        for ch_cfg in config.channels:
            if ch_cfg.enabled:
                kwargs = dict(ch_kw.get(ch_cfg.id, {}))
                if ch_cfg.type == "discord_webhook" and "stop_event" not in kwargs:
                    kwargs["stop_event"] = self._stop_event
                self._channels[ch_cfg.id] = create_channel(ch_cfg, **kwargs)

        self._pull_sources: dict[str, BaseSource] = {}
        self._webhook_sources: dict[str, HttpWebhookReceiverSource] = {}
        for src_cfg in config.sources:
            if not src_cfg.enabled:
                continue
            src = create_source(src_cfg)
            if isinstance(src, HttpWebhookReceiverSource):
                self._webhook_sources[src.source_id] = src
            else:
                self._pull_sources[src.source_id] = src

        self._next_poll_at: dict[str, float] = {src_id: 0.0 for src_id in self._pull_sources}
        self._partial_deliveries: dict[tuple[str, str], set[str]] = {}
        self._in_flight: set[tuple[str, str]] = set()
        self._webhook_server: WebhookServer | None = None
        self._dry_run_mode = False

    @property
    def config(self) -> NotifierConfig:
        return self._config

    @property
    def state(self) -> StateStore:
        return self._state

    @property
    def channels(self) -> dict[str, BaseChannel]:
        return self._channels

    @property
    def pull_sources(self) -> dict[str, BaseSource]:
        return self._pull_sources

    @property
    def webhook_sources(self) -> dict[str, HttpWebhookReceiverSource]:
        return self._webhook_sources

    @property
    def webhook_server(self) -> WebhookServer | None:
        return self._webhook_server

    def request_stop(self) -> None:
        """Signal the runner loop to stop cleanly after in-flight deliveries complete."""
        self._stop_event.set()

    def _current_now_ms(self) -> int:
        if self._now_ms_fn is not None:
            return int(self._now_ms_fn())
        now_ms, _ = utc_now_ms_and_iso()
        return now_ms

    def start_webhook_server(self, *, dry_run: bool = False) -> WebhookServer | None:
        """Start the embedded HTTP webhook receiver if server.enabled is True."""
        self._dry_run_mode = dry_run
        if not self._config.server.enabled:
            return None
        if self._webhook_server is not None:
            return self._webhook_server
        self._webhook_server = WebhookServer(
            self._config.server,
            self._webhook_sources,
            self._handle_webhook_events,
        )
        self._webhook_server.start()
        return self._webhook_server

    def stop_webhook_server(self) -> None:
        """Stop the embedded HTTP webhook receiver if running."""
        if self._webhook_server is not None:
            self._webhook_server.stop()
            self._webhook_server = None

    def _record_partial_success(self, source_id: str, event_id: str, channel_id: str) -> None:
        key = (source_id, event_id)
        delivered = self._partial_deliveries.setdefault(key, set())
        delivered.add(channel_id)
        max_cached = self._config.runtime.max_sent_ids_per_source
        if len(self._partial_deliveries) > max_cached:
            oldest_key = next(iter(self._partial_deliveries))
            if oldest_key != key:
                self._partial_deliveries.pop(oldest_key, None)

    def _dispatch_event_internal(
        self,
        source: BaseSource,
        event: NormalizedEvent,
        *,
        dry_run: bool = False,
        advance_cursor_allowed: bool = True,
    ) -> tuple[bool, int, int, bool, bool, bool]:
        """Route and deliver one event without holding self._lock during network I/O.

        Returns (all_ok, ok_count, fail_count, ack_ok, unmatched, was_duplicate).
        """
        key = (source.source_id, event.event_id)
        with self._lock:
            if self._state.has_sent(source.source_id, event.event_id) or key in self._in_flight:
                return True, 0, 0, False, False, True

            plans = self._router.resolve(event)
            active_plans = [p for p in plans if p.channel_id in self._channels]

            if not active_plans:
                LOGGER.debug(
                    "No enabled channels matched source=%s event=%s group=%s tag=%s",
                    source.source_id,
                    event.event_id,
                    event.group_key,
                    event.tag,
                )
                if not dry_run:
                    cursor_val = event.event_id if advance_cursor_allowed else ""
                    self._state.record_sent(source.source_id, event.event_id, cursor=cursor_val)
                    self._state.save()
                return True, 0, 0, False, True, False

            already_ok_channels = set(self._partial_deliveries.get(key, set()))
            self._in_flight.add(key)

        ok_count = 0
        fail_count = 0
        newly_ok_channels: list[str] = []
        ack_ok = False
        completed = False

        try:
            for plan in active_plans:
                if plan.channel_id in already_ok_channels:
                    continue
                channel = self._channels[plan.channel_id]
                result = channel.send(event, mention=plan.mention, dry_run=dry_run)
                if result.ok:
                    ok_count += 1
                    newly_ok_channels.append(plan.channel_id)
                else:
                    fail_count += 1
                    LOGGER.error(
                        "Delivery failed: source=%s event=%s channel=%s status=%s error=%s",
                        source.source_id,
                        event.event_id,
                        plan.channel_id,
                        result.status_code,
                        result.error,
                    )

            if fail_count == 0 and not dry_run and source.should_ack():
                ack_ok = source.acknowledge(event)
                if not ack_ok:
                    LOGGER.warning(
                        "Post-delivery ack failed for source=%s event=%s (delivery already succeeded)",
                        source.source_id,
                        event.event_id,
                    )
            completed = True
        finally:
            with self._lock:
                self._in_flight.discard(key)
                if not dry_run:
                    if completed and fail_count == 0:
                        self._partial_deliveries.pop(key, None)
                        cursor_val = event.event_id if advance_cursor_allowed else ""
                        self._state.record_sent(source.source_id, event.event_id, cursor=cursor_val)
                        self._state.save()
                    else:
                        for ch_id in newly_ok_channels:
                            self._record_partial_success(source.source_id, event.event_id, ch_id)

        if fail_count > 0:
            return False, ok_count, fail_count, False, False, False
        return True, ok_count, 0, ack_ok, False, False

    def dispatch_event(
        self,
        source: BaseSource,
        event: NormalizedEvent,
        *,
        dry_run: bool = False,
        advance_cursor_allowed: bool = True,
    ) -> tuple[bool, int, int, bool, bool]:
        """Route and deliver one event across all matching enabled channels.

        Returns (all_ok, ok_count, fail_count, ack_ok, unmatched).
        A source ack is invoked strictly after 100% of matching enabled channels succeed.
        """
        all_ok, ok_cnt, fail_cnt, ack_ok, unmatched, _ = self._dispatch_event_internal(
            source,
            event,
            dry_run=dry_run,
            advance_cursor_allowed=advance_cursor_allowed,
        )
        return all_ok, ok_cnt, fail_cnt, ack_ok, unmatched

    def _handle_webhook_events(
        self,
        source: HttpWebhookReceiverSource,
        events: list[NormalizedEvent],
    ) -> WebhookDispatchSummary:
        delivered = 0
        failed = 0
        skipped_dup = 0

        for ev in events:
            all_ok, ok_cnt, fail_cnt, _, _, was_dup = self._dispatch_event_internal(
                source,
                ev,
                dry_run=self._dry_run_mode,
                advance_cursor_allowed=False,
            )
            if was_dup:
                skipped_dup += 1
                continue
            delivered += ok_cnt
            failed += fail_cnt if not all_ok else 0

        return WebhookDispatchSummary(
            received=len(events),
            delivered=delivered,
            failed=failed,
            skipped_duplicate=skipped_dup,
        )

    def poll_source(self, source: BaseSource, *, dry_run: bool = False) -> CycleStats:
        """Poll a single pull-based source and dispatch all returned events."""
        stats = CycleStats(polled_sources=1)
        now_ms = self._current_now_ms()
        try:
            batch = source.poll(self._state, now_ms=now_ms, dry_run=dry_run)
        except SourceError as exc:
            stats.source_errors += 1
            LOGGER.error("%s", exc)
            return stats
        except Exception as exc:  # pragma: no cover - defensive 24/7 isolation guard
            stats.source_errors += 1
            LOGGER.exception("Unexpected error polling source '%s': %s", source.source_id, exc)
            return stats

        stats.skipped_initial += batch.skipped_initial
        stats.skipped_duplicate += batch.skipped_duplicate
        stats.skipped_stale += batch.skipped_stale

        # Prefix-safe cursor progression: stop advancing cursor after the first failed event
        # so failed events are retried cleanly on the next poll while succeeded events stay deduped.
        prefix_ok = True
        for ev in batch.events:
            stats.events_processed += 1
            all_ok, ok_cnt, fail_cnt, ack_ok, unmatched = self.dispatch_event(
                source,
                ev,
                dry_run=dry_run,
                advance_cursor_allowed=prefix_ok,
            )
            stats.deliveries_ok += ok_cnt
            stats.deliveries_failed += fail_cnt
            if unmatched:
                stats.unmatched_events += 1
            if not all_ok:
                prefix_ok = False
            elif not dry_run and source.should_ack() and not unmatched:
                if ack_ok:
                    stats.acks_ok += 1
                else:
                    stats.acks_failed += 1

        if prefix_ok and not dry_run and batch.trailing_cursor:
            with self._lock:
                self._state.record_cursor(source.source_id, batch.trailing_cursor)
                self._state.save()

        return stats

    def poll_once(self, *, dry_run: bool = False, force_all: bool = True) -> CycleStats:
        """Poll all due (or all enabled when force_all=True) pull sources once."""
        total = CycleStats()
        now_mono = self._clock()

        for src_id, source in self._pull_sources.items():
            if self._stop_event.is_set():
                break
            due_at = self._next_poll_at.get(src_id, 0.0)
            if not force_all and now_mono < due_at:
                continue

            sub = self.poll_source(source, dry_run=dry_run)
            total.polled_sources += sub.polled_sources
            total.source_errors += sub.source_errors
            total.events_processed += sub.events_processed
            total.deliveries_ok += sub.deliveries_ok
            total.deliveries_failed += sub.deliveries_failed
            total.acks_ok += sub.acks_ok
            total.acks_failed += sub.acks_failed
            total.skipped_initial += sub.skipped_initial
            total.skipped_duplicate += sub.skipped_duplicate
            total.skipped_stale += sub.skipped_stale
            total.unmatched_events += sub.unmatched_events

            interval = source.poll_interval_sec or 5.0
            delay = self._config.runtime.error_backoff_sec if sub.source_errors > 0 else interval
            self._next_poll_at[src_id] = self._clock() + delay

        return total

    def send_test_notification(
        self,
        *,
        dry_run: bool = False,
        channel_ids: list[str] | None = None,
    ) -> list[DeliveryResult]:
        """Send a synthetic diagnostic notification directly to enabled channels."""
        now_ms, iso_utc = utc_now_ms_and_iso(self._current_now_ms())
        event = NormalizedEvent(
            source_id="notifierbot",
            event_id=f"test-{now_ms}",
            group_key="diagnostics",
            tag="OK",
            timestamp_utc=iso_utc,
            timestamp_epoch_ms=now_ms,
            title="NotifierBot — Test Notification",
            summary="Connectivity, formatting, and channel delivery check.",
            color_hex="#22C55E",
            fields=(
                EventField(name="Version", value=__version__, inline=True),
                EventField(name="Mode", value="dry-run" if dry_run else "live", inline=True),
                EventField(name="Enabled Sources", value=str(len(self._pull_sources) + len(self._webhook_sources)), inline=True),
                EventField(name="Enabled Channels", value=str(len(self._channels)), inline=True),
            ),
            link_url="",
            raw={"kind": "diagnostic_test", "version": __version__},
        )

        target_ids = channel_ids if channel_ids is not None else list(self._channels.keys())
        results: list[DeliveryResult] = []
        for ch_id in target_ids:
            channel = self._channels.get(ch_id)
            if channel is None:
                results.append(
                    DeliveryResult(
                        channel_id=ch_id,
                        event_id=event.event_id,
                        ok=False,
                        error=f"Channel '{ch_id}' is not enabled or does not exist",
                    )
                )
                continue
            results.append(channel.send(event, dry_run=dry_run))
        return results

    def _install_signal_handlers(self) -> dict[int, Any]:
        previous: dict[int, Any] = {}
        if threading.current_thread() is not threading.main_thread():
            return previous

        def _handle(signum: int, _frame: Any) -> None:
            sig_name = signal.Signals(signum).name
            LOGGER.info("Received %s; finishing in-flight deliveries and shutting down...", sig_name)
            self.request_stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous[int(sig)] = signal.getsignal(sig)
                signal.signal(sig, _handle)
            except (ValueError, OSError):
                pass
        return previous

    def _restore_signal_handlers(self, previous: dict[int, Any]) -> None:
        for sig_num, handler in previous.items():
            try:
                signal.signal(sig_num, handler)
            except (ValueError, OSError):
                pass

    def run_forever(
        self,
        *,
        dry_run: bool = False,
        once: bool = False,
        max_cycles: int | None = None,
        install_signals: bool = True,
    ) -> int:
        """Run the 24/7 notification loop until stopped, once completes, or max_cycles reached."""
        if max_cycles is not None and max_cycles < 1:
            raise ValueError("max_cycles must be >= 1")

        self._stop_event.clear()
        self._dry_run_mode = dry_run
        prev_signals = self._install_signal_handlers() if install_signals else {}

        has_sources = bool(self._pull_sources or self._webhook_sources)
        has_channels = bool(self._channels)

        if not has_sources or not has_channels:
            LOGGER.info(
                "NotifierBot started with %d enabled source(s), %d enabled channel(s), and %d route(s). "
                "Run './scripts/init_config.sh --with-demo' for an offline demo or "
                "'./scripts/init_config.sh --copy-examples' to configure sources and channels.",
                len(self._pull_sources) + len(self._webhook_sources),
                len(self._channels),
                len(self._config.routes),
            )

        if self._webhook_sources and not self._config.server.enabled:
            LOGGER.warning(
                "%d http_webhook_receiver source(s) enabled (%s), but server.enabled is false; "
                "inbound webhooks will not be accepted until server.enabled is set to true.",
                len(self._webhook_sources),
                ", ".join(sorted(self._webhook_sources.keys())),
            )

        try:
            if once:
                self.poll_once(dry_run=dry_run, force_all=True)
                return 0

            if self._config.server.enabled:
                self.start_webhook_server(dry_run=dry_run)

            cycles = 0
            while not self._stop_event.is_set():
                if self._pull_sources:
                    force = cycles == 0
                    stats = self.poll_once(dry_run=dry_run, force_all=force)
                    if stats.polled_sources > 0:
                        cycles += 1
                else:
                    cycles += 1

                if max_cycles is not None and cycles >= max_cycles:
                    break

                # Compute next wake delay in bounded increments for responsive shutdown
                if self._pull_sources:
                    now_mono = self._clock()
                    next_due = min(self._next_poll_at.values())
                    wait_sec = max(0.05, min(next_due - now_mono, 0.5))
                else:
                    wait_sec = 0.5
                self._stop_event.wait(wait_sec)

            return 0
        finally:
            self.stop_webhook_server()
            if not dry_run:
                try:
                    self._state.save()
                except Exception:  # pragma: no cover - defensive shutdown guard
                    LOGGER.exception("Failed to flush state store during shutdown")
            if prev_signals:
                self._restore_signal_handlers(prev_signals)
