"""Declarative dot-path extraction, template rendering, value formatting, and event mapping."""

from __future__ import annotations

import json
import math
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from notifierbot.config import EventMappingConfig
from notifierbot.models import EventField, NormalizedEvent

_TEMPLATE_TOKEN_RE = re.compile(r"(\{\{|\}\}|\{([^{}]+)\})")


class MappingError(ValueError):
    """Raised when an incoming raw item cannot be mapped into a NormalizedEvent."""


def utc_now_ms_and_iso(now_ms: int | None = None) -> tuple[int, str]:
    """Return canonical (epoch_ms, ISO-8601 UTC string)."""
    if now_ms is None:
        dt = datetime.now(timezone.utc)
        epoch_ms = int(dt.timestamp() * 1000)
    else:
        epoch_ms = int(now_ms)
        try:
            dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=timezone.utc)
        except (ValueError, OverflowError, OSError) as exc:
            raise MappingError(f"Timestamp out of supported range: {epoch_ms}") from exc
    iso = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return epoch_ms, iso


def extract_dot_path(data: Any, path: str) -> tuple[bool, Any]:
    """Traverse dot-separated paths across dicts, list indices, and embedded JSON strings.

    Returns (found, value). Empty path returns (True, data).
    """
    if not path:
        return True, data

    current = data
    segments = path.split(".")
    for segment in segments:
        if isinstance(current, str):
            stripped = current.strip()
            if (stripped.startswith("{") and stripped.endswith("}")) or (
                stripped.startswith("[") and stripped.endswith("]")
            ):
                try:
                    current = json.loads(stripped)
                except json.JSONDecodeError:
                    return False, None
            else:
                return False, None

        if isinstance(current, dict):
            if segment not in current:
                return False, None
            current = current[segment]
        elif isinstance(current, list):
            if not segment.isdigit():
                return False, None
            idx = int(segment)
            if idx < 0 or idx >= len(current):
                return False, None
            current = current[idx]
        else:
            return False, None

    return True, current


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            fval = float(stripped)
        except ValueError:
            return None
        return fval if math.isfinite(fval) else None
    return None


def parse_timestamp(value: Any, unit: str) -> tuple[int, str]:
    """Parse an epoch-ms, epoch-s, or ISO-8601 value into (epoch_ms, ISO-8601 UTC)."""
    if value is None or isinstance(value, bool):
        raise MappingError(f"Invalid timestamp value: {value!r}")

    if unit == "ms":
        num = _to_finite_float(value)
        if num is None:
            raise MappingError(f"Expected numeric ms timestamp, got {value!r}")
        epoch_ms = int(round(num))
        return utc_now_ms_and_iso(epoch_ms)

    if unit == "s":
        num = _to_finite_float(value)
        if num is None:
            raise MappingError(f"Expected numeric s timestamp, got {value!r}")
        epoch_ms = int(round(num * 1000.0))
        return utc_now_ms_and_iso(epoch_ms)

    if unit == "iso":
        if not isinstance(value, str) or not value.strip():
            raise MappingError(f"Expected ISO-8601 timestamp string, got {value!r}")
        text = value.strip()
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise MappingError(f"Invalid ISO-8601 timestamp '{value}': {exc}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        epoch_ms = int(dt.timestamp() * 1000)
        return epoch_ms, dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    raise MappingError(f"Unsupported timestamp_unit: {unit!r}")


def _zero_safe(val: float, eps: float = 1e-12) -> float:
    return 0.0 if abs(val) < eps else val


def format_value(value: Any, fmt: str = "raw") -> str | None:
    """Format a raw extracted value using a built-in domain-agnostic formatter.

    Returns None when the value is None or cannot be formatted cleanly so callers
    can omit missing/invalid fields gracefully.
    """
    if value is None:
        return None

    if fmt == "raw":
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (dict, list)):
            return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        text = str(value)
        return text if text != "" else None

    if fmt == "percent":
        num = _to_finite_float(value)
        if num is None:
            return None
        return f"{_zero_safe(num * 100.0):.1f}%"

    if fmt == "signed_percent":
        num = _to_finite_float(value)
        if num is None:
            return None
        scaled = _zero_safe(num * 100.0)
        return f"{scaled:+.2f}%"

    if fmt == "percent_100":
        num = _to_finite_float(value)
        if num is None:
            return None
        return f"{_zero_safe(num):.1f}%"

    if fmt == "signed_percent_100":
        num = _to_finite_float(value)
        if num is None:
            return None
        return f"{_zero_safe(num):+.2f}%"

    if fmt == "float2":
        num = _to_finite_float(value)
        if num is None:
            return None
        return f"{_zero_safe(num):.2f}"

    if fmt == "float4":
        num = _to_finite_float(value)
        if num is None:
            return None
        return f"{_zero_safe(num):.4f}"

    if fmt == "int":
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return str(value)
        num = _to_finite_float(value)
        if num is None:
            return None
        return str(int(round(num)))

    if fmt == "iso_utc":
        if isinstance(value, str):
            try:
                _, iso = parse_timestamp(value, "iso")
                return iso
            except MappingError:
                num = _to_finite_float(value)
                if num is None:
                    return None
                unit = "ms" if abs(num) >= 1e11 else "s"
                try:
                    _, iso = parse_timestamp(num, unit)
                    return iso
                except MappingError:
                    return None
        num = _to_finite_float(value)
        if num is None:
            return None
        unit = "ms" if abs(num) >= 1e11 else "s"
        try:
            _, iso = parse_timestamp(num, unit)
            return iso
        except MappingError:
            return None

    raise MappingError(f"Unsupported field format: {fmt!r}")


def render_template(
    template: str,
    raw: Any,
    builtins: dict[str, Any] | None = None,
) -> str:
    """Render {dot.path} placeholders safely against raw data and optional builtins."""
    if not template:
        return ""

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token == "{{":
            return "{"
        if token == "}}":
            return "}"
        expr = match.group(2).strip()
        if not expr:
            return ""
        found, val = extract_dot_path(raw, expr)
        if found and val is not None:
            rendered = format_value(val, "raw")
            return rendered if rendered is not None else ""
        if builtins and expr in builtins and builtins[expr] is not None:
            rendered = format_value(builtins[expr], "raw")
            return rendered if rendered is not None else ""
        return ""

    return _TEMPLATE_TOKEN_RE.sub(_replace, template)


def parse_hex_color(color_hex: str) -> int:
    """Convert a #RRGGBB hex string into a 24-bit integer color value."""
    text = color_hex.strip()
    if len(text) == 7 and text.startswith("#"):
        return int(text[1:], 16)
    raise MappingError(f"Invalid hex color: {color_hex!r}")


def extract_items_from_payload(payload: Any, items_path: str) -> list[dict[str, Any]]:
    """Extract a list of raw event dicts from a JSON payload using items_path."""
    found, target = extract_dot_path(payload, items_path)
    if not found or target is None:
        return []
    if isinstance(target, dict):
        return [target]
    if isinstance(target, list):
        items: list[dict[str, Any]] = []
        for idx, elem in enumerate(target):
            if not isinstance(elem, dict):
                raise MappingError(
                    f"Expected JSON object at items[{idx}], got {type(elem).__name__}"
                )
            items.append(elem)
        return items
    raise MappingError(
        f"Expected JSON array or object at items_path '{items_path}', got {type(target).__name__}"
    )


def _extract_event_id(
    item: dict[str, Any],
    id_path: str,
    *,
    allow_generated_id: bool,
) -> str:
    if id_path:
        found, val = extract_dot_path(item, id_path)
        if found and val is not None and not isinstance(val, (bool, dict, list)):
            text = str(val).strip()
            if text:
                return text
    if allow_generated_id:
        return f"gen-{uuid.uuid4().hex[:12]}"
    raise MappingError(f"Missing or invalid event identifier at id_path '{id_path}'")


def map_raw_item_to_event(
    source_id: str,
    item: dict[str, Any],
    mapping: EventMappingConfig,
    *,
    now_ms: int | None = None,
    allow_generated_id: bool = False,
) -> NormalizedEvent:
    """Transform a raw JSON object into a domain-agnostic NormalizedEvent."""
    if not isinstance(item, dict):
        raise MappingError(f"Raw event item must be a dict, got {type(item).__name__}")

    event_id = _extract_event_id(item, mapping.id_path, allow_generated_id=allow_generated_id)

    group_key = mapping.default_group
    if mapping.group_path:
        found, val = extract_dot_path(item, mapping.group_path)
        if found and val is not None:
            candidate = format_value(val, "raw")
            if candidate:
                group_key = candidate

    tag = mapping.default_tag
    if mapping.tag_path:
        found, val = extract_dot_path(item, mapping.tag_path)
        if found and val is not None:
            candidate = format_value(val, "raw")
            if candidate:
                tag = candidate

    epoch_ms, iso_utc = utc_now_ms_and_iso(now_ms)
    if mapping.timestamp_path:
        found, ts_val = extract_dot_path(item, mapping.timestamp_path)
        if found and ts_val is not None:
            try:
                epoch_ms, iso_utc = parse_timestamp(ts_val, mapping.timestamp_unit)
            except MappingError:
                epoch_ms, iso_utc = utc_now_ms_and_iso(now_ms)

    builtins = {
        "source_id": source_id,
        "event_id": event_id,
        "group_key": group_key,
        "tag": tag,
        "timestamp_utc": iso_utc,
    }

    title = render_template(mapping.title_template, item, builtins).strip()
    if not title:
        title = f"{source_id} ({group_key}) — {tag}"

    summary = render_template(mapping.summary_template, item, builtins).strip()

    link_url = ""
    if mapping.link_url_template:
        candidate_url = render_template(mapping.link_url_template, item, builtins).strip()
        try:
            parsed = urlsplit(candidate_url)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.scheme in ("http", "https") and parsed.netloc:
            link_url = candidate_url

    color_hex = mapping.color_map.get(tag, mapping.default_color)

    fields: list[EventField] = []
    for fcfg in mapping.fields:
        found, fval = extract_dot_path(item, fcfg.path)
        if not found or fval is None:
            continue
        formatted = format_value(fval, fcfg.format)
        if formatted is None:
            continue
        fields.append(EventField(name=fcfg.name, value=formatted, inline=fcfg.inline))

    return NormalizedEvent(
        source_id=source_id,
        event_id=event_id,
        group_key=group_key,
        tag=tag,
        timestamp_utc=iso_utc,
        timestamp_epoch_ms=epoch_ms,
        title=title,
        summary=summary,
        color_hex=color_hex,
        fields=tuple(fields),
        link_url=link_url,
        raw=item,
    )
