"""Atomic JSON StateStore for restart-safe cursors and bounded event deduplication."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from notifierbot.mapping import utc_now_ms_and_iso

_INT_RE = re.compile(r"^-?\d+$")


def advance_cursor(current: str, candidate: str) -> str:
    """Advance cursor monotonically for numeric IDs or sequentially for opaque cursors."""
    cand = candidate.strip()
    if not cand:
        return current
    curr = current.strip()
    if not curr:
        return cand
    if _INT_RE.fullmatch(curr) and _INT_RE.fullmatch(cand):
        return str(max(int(curr), int(cand)))
    return cand


@dataclass
class SourceState:
    """Persisted state for a single source_id."""

    initialized: bool = False
    last_cursor: str = ""
    sent_ids: list[str] = field(default_factory=list)
    updated_at_utc: str = ""
    _sent_set: set[str] = field(default_factory=set, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._sent_set = set(self.sent_ids)

    def has_sent(self, event_id: str) -> bool:
        return event_id in self._sent_set

    def add_sent(self, event_id: str, max_size: int) -> None:
        if not event_id or event_id in self._sent_set:
            return
        self.sent_ids.append(event_id)
        self._sent_set.add(event_id)
        if len(self.sent_ids) > max_size:
            overflow = len(self.sent_ids) - max_size
            for removed in self.sent_ids[:overflow]:
                self._sent_set.discard(removed)
            del self.sent_ids[:overflow]

    def to_dict(self) -> dict[str, Any]:
        return {
            "initialized": self.initialized,
            "last_cursor": self.last_cursor,
            "sent_ids": list(self.sent_ids),
            "updated_at_utc": self.updated_at_utc,
        }


class StateStore:
    """Thread-safe, atomically persisted per-source cursor and deduplication store."""

    SCHEMA_VERSION = 1

    def __init__(self, path: str | Path, max_sent_ids_per_source: int = 2000) -> None:
        if max_sent_ids_per_source < 1:
            raise ValueError("max_sent_ids_per_source must be >= 1")
        self._path = Path(path)
        self._max_sent_ids = max_sent_ids_per_source
        self._lock = threading.RLock()
        self._sources: dict[str, SourceState] = {}
        self._dirty = False
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> None:
        with self._lock:
            if not self._path.exists():
                self._sources = {}
                return
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"Failed to load state store '{self._path}': {exc}") from exc
            if not isinstance(raw, dict):
                raise RuntimeError(f"Invalid state store format in '{self._path}': root must be object")
            raw_sources = raw.get("sources", {})
            if not isinstance(raw_sources, dict):
                raise RuntimeError(f"Invalid state store format in '{self._path}': sources must be object")

            loaded: dict[str, SourceState] = {}
            for src_id, src_obj in raw_sources.items():
                if not isinstance(src_obj, dict):
                    continue
                raw_ids = src_obj.get("sent_ids", [])
                clean_ids: list[str] = []
                seen: set[str] = set()
                if isinstance(raw_ids, list):
                    for item in raw_ids:
                        if isinstance(item, str) and item and item not in seen:
                            clean_ids.append(item)
                            seen.add(item)
                if len(clean_ids) > self._max_sent_ids:
                    clean_ids = clean_ids[-self._max_sent_ids :]
                raw_cursor = src_obj.get("last_cursor")
                raw_updated = src_obj.get("updated_at_utc")
                loaded[str(src_id)] = SourceState(
                    initialized=bool(src_obj.get("initialized", False)),
                    last_cursor="" if raw_cursor is None else str(raw_cursor),
                    sent_ids=clean_ids,
                    updated_at_utc="" if raw_updated is None else str(raw_updated),
                )
            self._sources = loaded

    def _get_or_create(self, source_id: str) -> SourceState:
        state = self._sources.get(source_id)
        if state is None:
            state = SourceState()
            self._sources[source_id] = state
        return state

    def is_initialized(self, source_id: str) -> bool:
        with self._lock:
            state = self._sources.get(source_id)
            return bool(state and state.initialized)

    def get_cursor(self, source_id: str) -> str:
        with self._lock:
            state = self._sources.get(source_id)
            return state.last_cursor if state is not None else ""

    def has_sent(self, source_id: str, event_id: str) -> bool:
        with self._lock:
            state = self._sources.get(source_id)
            return state.has_sent(event_id) if state is not None else False

    def sent_count(self, source_id: str) -> int:
        with self._lock:
            state = self._sources.get(source_id)
            return len(state.sent_ids) if state is not None else 0

    def mark_initialized(self, source_id: str, *, last_cursor: str = "") -> None:
        with self._lock:
            state = self._get_or_create(source_id)
            state.initialized = True
            if last_cursor:
                state.last_cursor = advance_cursor(state.last_cursor, last_cursor)
            _, state.updated_at_utc = utc_now_ms_and_iso()
            self._dirty = True

    def record_sent(
        self,
        source_id: str,
        event_id: str,
        *,
        cursor: str = "",
        mark_init: bool = True,
    ) -> None:
        with self._lock:
            state = self._get_or_create(source_id)
            if mark_init:
                state.initialized = True
            state.add_sent(event_id, self._max_sent_ids)
            if cursor:
                state.last_cursor = advance_cursor(state.last_cursor, cursor)
            _, state.updated_at_utc = utc_now_ms_and_iso()
            self._dirty = True

    def record_cursor(self, source_id: str, cursor: str, *, mark_init: bool = True) -> None:
        with self._lock:
            state = self._get_or_create(source_id)
            if mark_init:
                state.initialized = True
            if cursor:
                state.last_cursor = advance_cursor(state.last_cursor, cursor)
            _, state.updated_at_utc = utc_now_ms_and_iso()
            self._dirty = True

    @property
    def is_dirty(self) -> bool:
        with self._lock:
            return self._dirty

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "version": self.SCHEMA_VERSION,
                "sources": {
                    src_id: src_state.to_dict()
                    for src_id, src_state in sorted(self._sources.items())
                },
            }

    def save(self, *, force: bool = False) -> None:
        """Atomically persist state JSON to disk via temp file + fsync + os.replace."""
        with self._lock:
            if not force and not self._dirty:
                return
            payload = json.dumps(self.snapshot(), indent=2, ensure_ascii=False) + "\n"
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self._path.parent,
                    prefix=f".{self._path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    tmp_path = Path(handle.name)
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, self._path)
                tmp_path = None
                self._dirty = False
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
