"""Strict JSON configuration loading, validation, auto-bootstrap, and workspace init."""

from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_-]+$")
HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
VALID_TIMESTAMP_UNITS = frozenset({"ms", "s", "iso"})
VALID_FIELD_FORMATS = frozenset(
    {
        "raw",
        "percent",
        "signed_percent",
        "percent_100",
        "signed_percent_100",
        "float2",
        "float4",
        "int",
        "iso_utc",
    }
)
VALID_FILTER_OPS = frozenset(
    {"==", "!=", ">", ">=", "<", "<=", "in", "not_in", "contains"}
)
NUMERIC_FILTER_OPS = frozenset({">", ">=", "<", "<="})
LIST_FILTER_OPS = frozenset({"in", "not_in"})
VALID_POLL_METHODS = frozenset({"GET", "POST"})
VALID_POLL_ORDERS = frozenset({"asc", "desc"})
VALID_ACK_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

DEFAULT_CONFIG_PATH = Path("configs/notifier.json")


class ConfigError(ValueError):
    """Raised when any configuration file fails strict schema or semantic validation."""


# ---------------------------------------------------------------------------
# Typed configuration dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuntimeConfig:
    state_path: str = "data/state.json"
    max_sent_ids_per_source: int = 2000
    log_level: str = "INFO"
    error_backoff_sec: float = 5.0


@dataclass(frozen=True)
class ServerConfig:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8090
    max_body_bytes: int = 1048576


@dataclass(frozen=True)
class FieldMappingConfig:
    name: str
    path: str
    format: str = "raw"
    inline: bool = True


@dataclass(frozen=True)
class EventMappingConfig:
    items_path: str
    id_path: str
    group_path: str
    default_group: str
    tag_path: str
    default_tag: str
    timestamp_path: str
    timestamp_unit: str
    title_template: str
    summary_template: str
    link_url_template: str
    color_map: dict[str, str]
    default_color: str
    fields: tuple[FieldMappingConfig, ...]


@dataclass(frozen=True)
class AckConfig:
    enabled: bool = False
    method: str = "POST"
    url_template: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    auth_token_env: str = ""
    auth_header: str = ""
    auth_scheme: str = "Bearer"
    timeout_sec: float = 5.0


@dataclass(frozen=True)
class SourceConfig:
    id: str
    type: str
    enabled: bool


@dataclass(frozen=True)
class HttpJsonPollerSourceConfig(SourceConfig):
    url: str
    method: str
    query_params: dict[str, str]
    headers: dict[str, str]
    auth_token_env: str
    auth_header: str
    auth_scheme: str
    poll_interval_sec: float
    timeout_sec: float
    cursor_param: str
    cursor_initial: str
    skip_existing_on_first_run: bool
    max_event_age_sec: int
    event_mapping: EventMappingConfig
    ack: AckConfig
    order: str = "asc"


@dataclass(frozen=True)
class HttpWebhookReceiverSourceConfig(SourceConfig):
    auth_token_env: str
    auth_header: str
    auth_scheme: str
    max_event_age_sec: int
    event_mapping: EventMappingConfig


@dataclass(frozen=True)
class SyntheticSourceConfig(SourceConfig):
    poll_interval_sec: float
    events_per_poll: int
    seed: int
    groups: tuple[str, ...]
    tags: tuple[str, ...]
    color_map: dict[str, str]
    default_color: str


@dataclass(frozen=True)
class ChannelConfig:
    id: str
    type: str
    enabled: bool


@dataclass(frozen=True)
class ConsoleChannelConfig(ChannelConfig):
    show_fields: bool = True
    include_raw: bool = False


@dataclass(frozen=True)
class DiscordWebhookChannelConfig(ChannelConfig):
    webhook_url_env: str
    webhook_url: str
    username: str
    avatar_url: str
    timeout_sec: float
    max_retries: int
    retry_backoff_sec: float
    rate_limit_max_wait_sec: float
    footer_template: str


@dataclass(frozen=True)
class FilterRuleConfig:
    path: str
    op: str
    value: Any


@dataclass(frozen=True)
class RouteConfig:
    id: str
    enabled: bool
    source_id: str
    group_keys: tuple[str, ...]
    tags: tuple[str, ...]
    filters: tuple[FilterRuleConfig, ...]
    channel_ids: tuple[str, ...]
    mention: str


@dataclass(frozen=True)
class NotifierConfig:
    runtime: RuntimeConfig
    server: ServerConfig
    sources: tuple[SourceConfig, ...]
    channels: tuple[ChannelConfig, ...]
    routes: tuple[RouteConfig, ...]
    config_path: Path | None = None

    def source_by_id(self, source_id: str) -> SourceConfig | None:
        for src in self.sources:
            if src.id == source_id:
                return src
        return None

    def channel_by_id(self, channel_id: str) -> ChannelConfig | None:
        for ch in self.channels:
            if ch.id == channel_id:
                return ch
        return None


@dataclass(frozen=True)
class InitResult:
    """Summary returned by init_config_workspace()."""

    config_path: Path
    created_files: tuple[Path, ...]
    overwritten_files: tuple[Path, ...]
    skipped_files: tuple[Path, ...]
    updated_notifier_json: bool
    demo_registered: bool


# ---------------------------------------------------------------------------
# Embedded fallback templates (used if templates/configs/ is unavailable)
# ---------------------------------------------------------------------------

EMBEDDED_NOTIFIER_TEMPLATE: dict[str, Any] = {
    "runtime": {
        "state_path": "data/state.json",
        "max_sent_ids_per_source": 2000,
        "log_level": "INFO",
        "error_backoff_sec": 5.0,
    },
    "server": {
        "enabled": False,
        "host": "127.0.0.1",
        "port": 8090,
        "max_body_bytes": 1048576,
    },
    "sources": [],
    "channels": [],
    "routes": [],
}

EMBEDDED_CONSOLE_CHANNEL_TEMPLATE: dict[str, Any] = {
    "id": "console",
    "type": "console",
    "enabled": True,
    "show_fields": True,
    "include_raw": False,
}

EMBEDDED_DEMO_SYNTHETIC_SOURCE_TEMPLATE: dict[str, Any] = {
    "id": "demo_synthetic",
    "type": "synthetic",
    "enabled": True,
    "poll_interval_sec": 5.0,
    "events_per_poll": 1,
    "seed": 42,
    "groups": ["service_alpha", "service_beta"],
    "tags": ["INFO", "OK", "WARNING", "ERROR"],
    "color_map": {
        "INFO": "#3B82F6",
        "OK": "#22C55E",
        "WARNING": "#F59E0B",
        "ERROR": "#EF4444",
    },
    "default_color": "#3B82F6",
}

EMBEDDED_DISCORD_CHANNEL_TEMPLATE: dict[str, Any] = {
    "id": "discord_general",
    "type": "discord_webhook",
    "enabled": True,
    "webhook_url_env": "NOTIFIER_DISCORD_WEBHOOK_URL",
    "webhook_url": "",
    "username": "NotifierBot",
    "avatar_url": "",
    "timeout_sec": 10.0,
    "max_retries": 3,
    "retry_backoff_sec": 1.0,
    "rate_limit_max_wait_sec": 30.0,
    "footer_template": "{source_id} | {group_key} | #{event_id}",
}

EMBEDDED_HTTP_POLLER_TEMPLATE: dict[str, Any] = {
    "id": "example_api_events",
    "type": "http_json_poller",
    "enabled": True,
    "url": "http://127.0.0.1:9000/api/events",
    "method": "GET",
    "query_params": {"status": "open", "limit": 50},
    "headers": {},
    "auth_token_env": "",
    "auth_header": "",
    "auth_scheme": "Bearer",
    "poll_interval_sec": 15.0,
    "timeout_sec": 10.0,
    "cursor_param": "since_id",
    "cursor_initial": "",
    "skip_existing_on_first_run": True,
    "max_event_age_sec": 3600,
    "order": "asc",
    "event_mapping": {
        "items_path": "events",
        "id_path": "id",
        "group_path": "service",
        "default_group": "default",
        "tag_path": "severity",
        "default_tag": "INFO",
        "timestamp_path": "created_at",
        "timestamp_unit": "iso",
        "title_template": "[{severity}] {service} — {title}",
        "summary_template": "{message}",
        "link_url_template": "",
        "color_map": {
            "OK": "#22C55E",
            "INFO": "#3B82F6",
            "WARNING": "#F59E0B",
            "ERROR": "#EF4444",
            "CRITICAL": "#DC2626",
        },
        "default_color": "#3B82F6",
        "fields": [
            {"name": "Host", "path": "host", "format": "raw", "inline": True},
            {"name": "Latency (ms)", "path": "metrics.latency_ms", "format": "float2", "inline": True},
            {"name": "Error Rate", "path": "metrics.error_rate", "format": "percent", "inline": True},
        ],
    },
    "ack": {
        "enabled": False,
        "method": "POST",
        "url_template": "http://127.0.0.1:9000/api/events/{id}/ack",
        "headers": {},
        "auth_token_env": "",
        "auth_header": "",
        "auth_scheme": "Bearer",
        "timeout_sec": 5.0,
    },
}

EMBEDDED_WEBHOOK_RECEIVER_TEMPLATE: dict[str, Any] = {
    "id": "server_hooks",
    "type": "http_webhook_receiver",
    "enabled": True,
    "auth_token_env": "",
    "auth_header": "",
    "auth_scheme": "",
    "max_event_age_sec": 0,
    "event_mapping": {
        "items_path": "",
        "id_path": "id",
        "group_path": "service",
        "default_group": "server",
        "tag_path": "level",
        "default_tag": "INFO",
        "timestamp_path": "timestamp",
        "timestamp_unit": "iso",
        "title_template": "[{level}] {service} — {title}",
        "summary_template": "{message}",
        "link_url_template": "",
        "color_map": {
            "OK": "#22C55E",
            "INFO": "#3B82F6",
            "WARNING": "#F59E0B",
            "ERROR": "#EF4444",
        },
        "default_color": "#3B82F6",
        "fields": [
            {"name": "Host", "path": "host", "format": "raw", "inline": True},
            {"name": "Exit Code", "path": "exit_code", "format": "int", "inline": True},
            {"name": "Duration (s)", "path": "duration_sec", "format": "float2", "inline": True},
        ],
    },
}

_DEMO_ROUTE_ENTRY: dict[str, Any] = {
    "id": "demo_route",
    "enabled": True,
    "source_id": "demo_synthetic",
    "group_keys": ["*"],
    "tags": ["*"],
    "filters": [],
    "channel_ids": ["console"],
    "mention": "",
}


# ---------------------------------------------------------------------------
# Strict low-level validation helpers
# ---------------------------------------------------------------------------


def _reject_unknown_keys(obj: dict[str, Any], allowed: set[str] | frozenset[str], ctx: str) -> None:
    unknown = sorted(set(obj.keys()) - set(allowed))
    if unknown:
        raise ConfigError(f"{ctx}: unknown key(s): {', '.join(unknown)}")


def _require_dict(val: Any, ctx: str) -> dict[str, Any]:
    if not isinstance(val, dict):
        raise ConfigError(f"{ctx}: expected JSON object, got {type(val).__name__}")
    return val


def _require_list(val: Any, ctx: str) -> list[Any]:
    if not isinstance(val, list):
        raise ConfigError(f"{ctx}: expected JSON array, got {type(val).__name__}")
    return val


def _require_bool(val: Any, ctx: str) -> bool:
    if not isinstance(val, bool):
        raise ConfigError(f"{ctx}: expected boolean, got {type(val).__name__}")
    return val


def _require_int(
    val: Any,
    ctx: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{ctx}: expected integer, got {type(val).__name__}")
    if min_value is not None and val < min_value:
        raise ConfigError(f"{ctx}: expected integer >= {min_value}, got {val}")
    if max_value is not None and val > max_value:
        raise ConfigError(f"{ctx}: expected integer <= {max_value}, got {val}")
    return val


def _require_float(
    val: Any,
    ctx: str,
    *,
    min_value: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"{ctx}: expected number, got {type(val).__name__}")
    fval = float(val)
    if not math.isfinite(fval):
        raise ConfigError(f"{ctx}: expected finite number, got {val}")
    if strictly_positive and fval <= 0.0:
        raise ConfigError(f"{ctx}: expected number > 0, got {fval}")
    if min_value is not None and fval < min_value:
        raise ConfigError(f"{ctx}: expected number >= {min_value}, got {fval}")
    return fval


def _require_str(val: Any, ctx: str, *, allow_empty: bool = False) -> str:
    if not isinstance(val, str):
        raise ConfigError(f"{ctx}: expected string, got {type(val).__name__}")
    if not allow_empty and not val.strip():
        raise ConfigError(f"{ctx}: expected non-empty string")
    return val


def _require_identifier(val: Any, ctx: str) -> str:
    text = _require_str(val, ctx, allow_empty=False)
    if not IDENTIFIER_RE.fullmatch(text):
        raise ConfigError(
            f"{ctx}: invalid identifier '{text}' (allowed pattern: [A-Za-z0-9_-]+)"
        )
    return text


def _require_http_url(
    val: Any,
    ctx: str,
    *,
    allow_template: bool = False,
    allow_full_placeholder: bool = False,
) -> str:
    text = _require_str(val, ctx, allow_empty=False).strip()
    if allow_full_placeholder and re.fullmatch(r"\{[^{}]+\}", text):
        return text
    probe = re.sub(r"\{[^{}]+\}", "placeholder", text) if allow_template else text
    try:
        parsed = urlsplit(probe)
    except ValueError as exc:
        raise ConfigError(f"{ctx}: invalid URL syntax: {exc}") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"{ctx}: expected valid http:// or https:// URL")
    return text


def _require_hex_color(val: Any, ctx: str) -> str:
    text = _require_str(val, ctx, allow_empty=False).strip()
    if not HEX_COLOR_RE.fullmatch(text):
        raise ConfigError(f"{ctx}: expected #RRGGBB hex color, got '{text}'")
    return text.upper()


def _require_str_dict(val: Any, ctx: str) -> dict[str, str]:
    obj = _require_dict(val, ctx)
    out: dict[str, str] = {}
    for k, v in obj.items():
        key = _require_str(k, f"{ctx} key", allow_empty=False)
        out[key] = _require_str(v, f"{ctx}.{key}", allow_empty=True)
    return out


def _require_query_params(val: Any, ctx: str) -> dict[str, str]:
    obj = _require_dict(val, ctx)
    out: dict[str, str] = {}
    for k, v in obj.items():
        key = _require_str(k, f"{ctx} key", allow_empty=False)
        if isinstance(v, bool):
            out[key] = "true" if v else "false"
        elif isinstance(v, (int, float)):
            if isinstance(v, float) and not math.isfinite(v):
                raise ConfigError(f"{ctx}.{key}: query parameter must be finite")
            out[key] = str(v)
        elif isinstance(v, str):
            out[key] = v
        else:
            raise ConfigError(
                f"{ctx}.{key}: expected string, number, or boolean, got {type(v).__name__}"
            )
    return out


def _require_color_map(val: Any, ctx: str) -> dict[str, str]:
    obj = _require_dict(val, ctx)
    out: dict[str, str] = {}
    for k, v in obj.items():
        key = _require_str(k, f"{ctx} key", allow_empty=False)
        out[key] = _require_hex_color(v, f"{ctx}.{key}")
    return out


def _require_str_list(val: Any, ctx: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    items = _require_list(val, ctx)
    if not allow_empty and not items:
        raise ConfigError(f"{ctx}: list must not be empty")
    return tuple(_require_str(item, f"{ctx}[{i}]", allow_empty=False) for i, item in enumerate(items))


def _validate_auth_pair(auth_header: str, auth_token_env: str, ctx: str) -> None:
    if bool(auth_header) != bool(auth_token_env):
        raise ConfigError(
            f"{ctx}: auth_header and auth_token_env must either both be set or both be empty"
        )


def _deep_merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _deep_merge_dicts(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _read_json_object(path: Path, ctx: str) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"{ctx}: file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"{ctx}: failed to parse JSON '{path}': {exc}") from exc
    return _require_dict(raw, ctx)


def _resolve_modular_entry(entry: Any, base_dir: Path, ctx: str) -> dict[str, Any]:
    obj = _require_dict(entry, ctx)
    if "config_path" not in obj:
        return obj
    rel_path = _require_str(obj["config_path"], f"{ctx}.config_path", allow_empty=False)
    target = Path(rel_path)
    if not target.is_absolute():
        target = (base_dir / target).resolve()
    base_data = _read_json_object(target, f"{ctx} ({rel_path})")
    overrides = {k: v for k, v in obj.items() if k != "config_path"}
    return _deep_merge_dicts(base_data, overrides)


# ---------------------------------------------------------------------------
# Section parsers
# ---------------------------------------------------------------------------


def _parse_runtime(raw: Any) -> RuntimeConfig:
    obj = _require_dict(raw, "runtime")
    _reject_unknown_keys(
        obj,
        {"state_path", "max_sent_ids_per_source", "log_level", "error_backoff_sec"},
        "runtime",
    )
    state_path = _require_str(obj.get("state_path", "data/state.json"), "runtime.state_path")
    max_sent = _require_int(
        obj.get("max_sent_ids_per_source", 2000),
        "runtime.max_sent_ids_per_source",
        min_value=1,
    )
    log_level = _require_str(obj.get("log_level", "INFO"), "runtime.log_level").upper()
    if log_level not in VALID_LOG_LEVELS:
        raise ConfigError(
            f"runtime.log_level: invalid value '{log_level}', expected one of {sorted(VALID_LOG_LEVELS)}"
        )
    error_backoff = _require_float(
        obj.get("error_backoff_sec", 5.0),
        "runtime.error_backoff_sec",
        strictly_positive=True,
    )
    return RuntimeConfig(
        state_path=state_path,
        max_sent_ids_per_source=max_sent,
        log_level=log_level,
        error_backoff_sec=error_backoff,
    )


def _parse_server(raw: Any) -> ServerConfig:
    obj = _require_dict(raw, "server")
    _reject_unknown_keys(obj, {"enabled", "host", "port", "max_body_bytes"}, "server")
    enabled = _require_bool(obj.get("enabled", False), "server.enabled")
    host = _require_str(obj.get("host", "127.0.0.1"), "server.host")
    port = _require_int(obj.get("port", 8090), "server.port", min_value=0, max_value=65535)
    max_body = _require_int(
        obj.get("max_body_bytes", 1048576),
        "server.max_body_bytes",
        min_value=1024,
    )
    return ServerConfig(enabled=enabled, host=host, port=port, max_body_bytes=max_body)


def _parse_field_mapping(raw: Any, ctx: str) -> FieldMappingConfig:
    obj = _require_dict(raw, ctx)
    _reject_unknown_keys(obj, {"name", "path", "format", "inline"}, ctx)
    name = _require_str(obj.get("name"), f"{ctx}.name")
    path = _require_str(obj.get("path"), f"{ctx}.path")
    fmt = _require_str(obj.get("format", "raw"), f"{ctx}.format")
    if fmt not in VALID_FIELD_FORMATS:
        raise ConfigError(
            f"{ctx}.format: invalid format '{fmt}', expected one of {sorted(VALID_FIELD_FORMATS)}"
        )
    inline = _require_bool(obj.get("inline", True), f"{ctx}.inline")
    return FieldMappingConfig(name=name, path=path, format=fmt, inline=inline)


def _parse_event_mapping(raw: Any, ctx: str, *, require_id_path: bool) -> EventMappingConfig:
    obj = _require_dict(raw, ctx)
    _reject_unknown_keys(
        obj,
        {
            "items_path",
            "id_path",
            "group_path",
            "default_group",
            "tag_path",
            "default_tag",
            "timestamp_path",
            "timestamp_unit",
            "title_template",
            "summary_template",
            "link_url_template",
            "color_map",
            "default_color",
            "fields",
        },
        ctx,
    )
    items_path = _require_str(obj.get("items_path", ""), f"{ctx}.items_path", allow_empty=True)
    id_path = _require_str(
        obj.get("id_path", ""),
        f"{ctx}.id_path",
        allow_empty=not require_id_path,
    )
    group_path = _require_str(obj.get("group_path", ""), f"{ctx}.group_path", allow_empty=True)
    default_group = _require_str(
        obj.get("default_group", "default"),
        f"{ctx}.default_group",
        allow_empty=False,
    )
    tag_path = _require_str(obj.get("tag_path", ""), f"{ctx}.tag_path", allow_empty=True)
    default_tag = _require_str(
        obj.get("default_tag", "INFO"),
        f"{ctx}.default_tag",
        allow_empty=False,
    )
    timestamp_path = _require_str(
        obj.get("timestamp_path", ""),
        f"{ctx}.timestamp_path",
        allow_empty=True,
    )
    timestamp_unit = _require_str(
        obj.get("timestamp_unit", "iso"),
        f"{ctx}.timestamp_unit",
        allow_empty=False,
    )
    if timestamp_unit not in VALID_TIMESTAMP_UNITS:
        raise ConfigError(
            f"{ctx}.timestamp_unit: invalid unit '{timestamp_unit}', expected one of {sorted(VALID_TIMESTAMP_UNITS)}"
        )
    title_template = _require_str(obj.get("title_template"), f"{ctx}.title_template")
    summary_template = _require_str(
        obj.get("summary_template", ""),
        f"{ctx}.summary_template",
        allow_empty=True,
    )
    link_url_template = _require_str(
        obj.get("link_url_template", ""),
        f"{ctx}.link_url_template",
        allow_empty=True,
    )
    if link_url_template:
        _require_http_url(
            link_url_template,
            f"{ctx}.link_url_template",
            allow_template=True,
            allow_full_placeholder=True,
        )
    color_map = _require_color_map(obj.get("color_map", {}), f"{ctx}.color_map")
    default_color = _require_hex_color(obj.get("default_color", "#3B82F6"), f"{ctx}.default_color")
    raw_fields = _require_list(obj.get("fields", []), f"{ctx}.fields")
    fields = tuple(
        _parse_field_mapping(item, f"{ctx}.fields[{i}]") for i, item in enumerate(raw_fields)
    )
    return EventMappingConfig(
        items_path=items_path,
        id_path=id_path,
        group_path=group_path,
        default_group=default_group,
        tag_path=tag_path,
        default_tag=default_tag,
        timestamp_path=timestamp_path,
        timestamp_unit=timestamp_unit,
        title_template=title_template,
        summary_template=summary_template,
        link_url_template=link_url_template,
        color_map=color_map,
        default_color=default_color,
        fields=fields,
    )


def _parse_ack(raw: Any, ctx: str) -> AckConfig:
    obj = _require_dict(raw, ctx)
    _reject_unknown_keys(
        obj,
        {
            "enabled",
            "method",
            "url_template",
            "headers",
            "auth_token_env",
            "auth_header",
            "auth_scheme",
            "timeout_sec",
        },
        ctx,
    )
    enabled = _require_bool(obj.get("enabled", False), f"{ctx}.enabled")
    method = _require_str(obj.get("method", "POST"), f"{ctx}.method").upper()
    if method not in VALID_ACK_METHODS:
        raise ConfigError(
            f"{ctx}.method: invalid HTTP method '{method}', expected one of {sorted(VALID_ACK_METHODS)}"
        )
    url_template = _require_str(
        obj.get("url_template", ""),
        f"{ctx}.url_template",
        allow_empty=not enabled,
    )
    if url_template:
        _require_http_url(url_template, f"{ctx}.url_template", allow_template=True)
    headers = _require_str_dict(obj.get("headers", {}), f"{ctx}.headers")
    auth_token_env = _require_str(
        obj.get("auth_token_env", ""), f"{ctx}.auth_token_env", allow_empty=True
    ).strip()
    auth_header = _require_str(
        obj.get("auth_header", ""), f"{ctx}.auth_header", allow_empty=True
    ).strip()
    _validate_auth_pair(auth_header, auth_token_env, ctx)
    auth_scheme = _require_str(
        obj.get("auth_scheme", "Bearer"), f"{ctx}.auth_scheme", allow_empty=True
    ).strip()
    timeout_sec = _require_float(
        obj.get("timeout_sec", 5.0), f"{ctx}.timeout_sec", strictly_positive=True
    )
    return AckConfig(
        enabled=enabled,
        method=method,
        url_template=url_template,
        headers=headers,
        auth_token_env=auth_token_env,
        auth_header=auth_header,
        auth_scheme=auth_scheme,
        timeout_sec=timeout_sec,
    )


def parse_source_dict(raw: Any, ctx: str = "source") -> SourceConfig:
    """Validate and parse a single source configuration dictionary."""
    obj = _require_dict(raw, ctx)
    src_id = _require_identifier(obj.get("id"), f"{ctx}.id")
    src_type = _require_str(obj.get("type"), f"{ctx}.type")
    enabled = _require_bool(obj.get("enabled", True), f"{ctx}.enabled")

    if src_type == "http_json_poller":
        _reject_unknown_keys(
            obj,
            {
                "id",
                "type",
                "enabled",
                "url",
                "method",
                "query_params",
                "headers",
                "auth_token_env",
                "auth_header",
                "auth_scheme",
                "poll_interval_sec",
                "timeout_sec",
                "cursor_param",
                "cursor_initial",
                "skip_existing_on_first_run",
                "max_event_age_sec",
                "order",
                "event_mapping",
                "ack",
            },
            ctx,
        )
        url = _require_http_url(obj.get("url"), f"{ctx}.url")
        method = _require_str(obj.get("method", "GET"), f"{ctx}.method").upper()
        if method not in VALID_POLL_METHODS:
            raise ConfigError(
                f"{ctx}.method: invalid poll method '{method}', expected one of {sorted(VALID_POLL_METHODS)}"
            )
        query_params = _require_query_params(obj.get("query_params", {}), f"{ctx}.query_params")
        headers = _require_str_dict(obj.get("headers", {}), f"{ctx}.headers")
        auth_token_env = _require_str(
            obj.get("auth_token_env", ""), f"{ctx}.auth_token_env", allow_empty=True
        ).strip()
        auth_header = _require_str(
            obj.get("auth_header", ""), f"{ctx}.auth_header", allow_empty=True
        ).strip()
        _validate_auth_pair(auth_header, auth_token_env, ctx)
        auth_scheme = _require_str(
            obj.get("auth_scheme", "Bearer"), f"{ctx}.auth_scheme", allow_empty=True
        ).strip()
        poll_interval_sec = _require_float(
            obj.get("poll_interval_sec", 15.0),
            f"{ctx}.poll_interval_sec",
            strictly_positive=True,
        )
        timeout_sec = _require_float(
            obj.get("timeout_sec", 10.0),
            f"{ctx}.timeout_sec",
            strictly_positive=True,
        )
        cursor_param = _require_str(
            obj.get("cursor_param", ""), f"{ctx}.cursor_param", allow_empty=True
        )
        cursor_initial = _require_str(
            obj.get("cursor_initial", ""), f"{ctx}.cursor_initial", allow_empty=True
        )
        skip_first = _require_bool(
            obj.get("skip_existing_on_first_run", True),
            f"{ctx}.skip_existing_on_first_run",
        )
        max_age = _require_int(
            obj.get("max_event_age_sec", 0), f"{ctx}.max_event_age_sec", min_value=0
        )
        order = _require_str(obj.get("order", "asc"), f"{ctx}.order").strip().lower()
        if order not in VALID_POLL_ORDERS:
            raise ConfigError(
                f"{ctx}.order: invalid order '{order}', expected one of {sorted(VALID_POLL_ORDERS)}"
            )
        if "event_mapping" not in obj:
            raise ConfigError(f"{ctx}: missing required section 'event_mapping'")
        mapping = _parse_event_mapping(
            obj["event_mapping"], f"{ctx}.event_mapping", require_id_path=True
        )
        ack = _parse_ack(obj.get("ack", {}), f"{ctx}.ack")
        return HttpJsonPollerSourceConfig(
            id=src_id,
            type=src_type,
            enabled=enabled,
            url=url,
            method=method,
            query_params=query_params,
            headers=headers,
            auth_token_env=auth_token_env,
            auth_header=auth_header,
            auth_scheme=auth_scheme,
            poll_interval_sec=poll_interval_sec,
            timeout_sec=timeout_sec,
            cursor_param=cursor_param,
            cursor_initial=cursor_initial,
            skip_existing_on_first_run=skip_first,
            max_event_age_sec=max_age,
            event_mapping=mapping,
            ack=ack,
            order=order,
        )

    if src_type == "http_webhook_receiver":
        _reject_unknown_keys(
            obj,
            {
                "id",
                "type",
                "enabled",
                "auth_token_env",
                "auth_header",
                "auth_scheme",
                "max_event_age_sec",
                "event_mapping",
            },
            ctx,
        )
        auth_token_env = _require_str(
            obj.get("auth_token_env", ""), f"{ctx}.auth_token_env", allow_empty=True
        ).strip()
        auth_header = _require_str(
            obj.get("auth_header", ""), f"{ctx}.auth_header", allow_empty=True
        ).strip()
        _validate_auth_pair(auth_header, auth_token_env, ctx)
        auth_scheme = _require_str(
            obj.get("auth_scheme", ""), f"{ctx}.auth_scheme", allow_empty=True
        ).strip()
        max_age = _require_int(
            obj.get("max_event_age_sec", 0), f"{ctx}.max_event_age_sec", min_value=0
        )
        if "event_mapping" not in obj:
            raise ConfigError(f"{ctx}: missing required section 'event_mapping'")
        mapping = _parse_event_mapping(
            obj["event_mapping"], f"{ctx}.event_mapping", require_id_path=False
        )
        return HttpWebhookReceiverSourceConfig(
            id=src_id,
            type=src_type,
            enabled=enabled,
            auth_token_env=auth_token_env,
            auth_header=auth_header,
            auth_scheme=auth_scheme,
            max_event_age_sec=max_age,
            event_mapping=mapping,
        )

    if src_type == "synthetic":
        _reject_unknown_keys(
            obj,
            {
                "id",
                "type",
                "enabled",
                "poll_interval_sec",
                "events_per_poll",
                "seed",
                "groups",
                "tags",
                "color_map",
                "default_color",
            },
            ctx,
        )
        poll_interval_sec = _require_float(
            obj.get("poll_interval_sec", 5.0),
            f"{ctx}.poll_interval_sec",
            strictly_positive=True,
        )
        events_per_poll = _require_int(
            obj.get("events_per_poll", 1),
            f"{ctx}.events_per_poll",
            min_value=1,
        )
        seed = _require_int(obj.get("seed", 42), f"{ctx}.seed")
        groups = _require_str_list(
            obj.get("groups", ["service_alpha", "service_beta"]),
            f"{ctx}.groups",
            allow_empty=False,
        )
        tags = _require_str_list(
            obj.get("tags", ["INFO", "OK", "WARNING", "ERROR"]),
            f"{ctx}.tags",
            allow_empty=False,
        )
        color_map = _require_color_map(obj.get("color_map", {}), f"{ctx}.color_map")
        default_color = _require_hex_color(
            obj.get("default_color", "#3B82F6"), f"{ctx}.default_color"
        )
        return SyntheticSourceConfig(
            id=src_id,
            type=src_type,
            enabled=enabled,
            poll_interval_sec=poll_interval_sec,
            events_per_poll=events_per_poll,
            seed=seed,
            groups=groups,
            tags=tags,
            color_map=color_map,
            default_color=default_color,
        )

    raise ConfigError(
        f"{ctx}.type: unsupported source type '{src_type}' "
        "(expected one of: http_json_poller, http_webhook_receiver, synthetic)"
    )


def parse_channel_dict(raw: Any, ctx: str = "channel") -> ChannelConfig:
    """Validate and parse a single channel configuration dictionary."""
    obj = _require_dict(raw, ctx)
    ch_id = _require_identifier(obj.get("id"), f"{ctx}.id")
    ch_type = _require_str(obj.get("type"), f"{ctx}.type")
    enabled = _require_bool(obj.get("enabled", True), f"{ctx}.enabled")

    if ch_type == "console":
        _reject_unknown_keys(obj, {"id", "type", "enabled", "show_fields", "include_raw"}, ctx)
        show_fields = _require_bool(obj.get("show_fields", True), f"{ctx}.show_fields")
        include_raw = _require_bool(obj.get("include_raw", False), f"{ctx}.include_raw")
        return ConsoleChannelConfig(
            id=ch_id,
            type=ch_type,
            enabled=enabled,
            show_fields=show_fields,
            include_raw=include_raw,
        )

    if ch_type == "discord_webhook":
        _reject_unknown_keys(
            obj,
            {
                "id",
                "type",
                "enabled",
                "webhook_url_env",
                "webhook_url",
                "username",
                "avatar_url",
                "timeout_sec",
                "max_retries",
                "retry_backoff_sec",
                "rate_limit_max_wait_sec",
                "footer_template",
            },
            ctx,
        )
        webhook_url_env = _require_str(
            obj.get("webhook_url_env", ""), f"{ctx}.webhook_url_env", allow_empty=True
        ).strip()
        webhook_url = _require_str(
            obj.get("webhook_url", ""), f"{ctx}.webhook_url", allow_empty=True
        ).strip()
        if bool(webhook_url_env) == bool(webhook_url):
            raise ConfigError(
                f"{ctx}: specify exactly one of 'webhook_url_env' or 'webhook_url'"
            )
        if webhook_url:
            webhook_url = _require_http_url(webhook_url, f"{ctx}.webhook_url")
        username = _require_str(
            obj.get("username", "NotifierBot"), f"{ctx}.username", allow_empty=True
        )
        avatar_url = _require_str(
            obj.get("avatar_url", ""), f"{ctx}.avatar_url", allow_empty=True
        ).strip()
        if avatar_url:
            avatar_url = _require_http_url(avatar_url, f"{ctx}.avatar_url")
        timeout_sec = _require_float(
            obj.get("timeout_sec", 10.0), f"{ctx}.timeout_sec", strictly_positive=True
        )
        max_retries = _require_int(
            obj.get("max_retries", 3), f"{ctx}.max_retries", min_value=0
        )
        retry_backoff_sec = _require_float(
            obj.get("retry_backoff_sec", 1.0),
            f"{ctx}.retry_backoff_sec",
            strictly_positive=True,
        )
        rate_limit_max_wait_sec = _require_float(
            obj.get("rate_limit_max_wait_sec", 30.0),
            f"{ctx}.rate_limit_max_wait_sec",
            strictly_positive=True,
        )
        footer_template = _require_str(
            obj.get("footer_template", "{source_id} | {group_key} | #{event_id}"),
            f"{ctx}.footer_template",
            allow_empty=True,
        )
        return DiscordWebhookChannelConfig(
            id=ch_id,
            type=ch_type,
            enabled=enabled,
            webhook_url_env=webhook_url_env,
            webhook_url=webhook_url,
            username=username,
            avatar_url=avatar_url,
            timeout_sec=timeout_sec,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            rate_limit_max_wait_sec=rate_limit_max_wait_sec,
            footer_template=footer_template,
        )

    raise ConfigError(
        f"{ctx}.type: unsupported channel type '{ch_type}' "
        "(expected one of: console, discord_webhook)"
    )


def _parse_filter_rule(raw: Any, ctx: str) -> FilterRuleConfig:
    obj = _require_dict(raw, ctx)
    _reject_unknown_keys(obj, {"path", "op", "value"}, ctx)
    path = _require_str(obj.get("path"), f"{ctx}.path")
    op = _require_str(obj.get("op"), f"{ctx}.op")
    if op not in VALID_FILTER_OPS:
        raise ConfigError(
            f"{ctx}.op: invalid filter operator '{op}', expected one of {sorted(VALID_FILTER_OPS)}"
        )
    if "value" not in obj:
        raise ConfigError(f"{ctx}: missing required key 'value'")
    value = obj["value"]
    if op in NUMERIC_FILTER_OPS:
        value = _require_float(value, f"{ctx}.value")
    elif op in LIST_FILTER_OPS:
        value = _require_list(value, f"{ctx}.value")
    elif op == "contains" and value is None:
        raise ConfigError(f"{ctx}.value: 'contains' value must not be null")
    return FilterRuleConfig(path=path, op=op, value=value)


def _parse_route(
    raw: Any,
    ctx: str,
    known_source_ids: set[str],
    known_channel_ids: set[str],
) -> RouteConfig:
    obj = _require_dict(raw, ctx)
    _reject_unknown_keys(
        obj,
        {
            "id",
            "enabled",
            "source_id",
            "group_keys",
            "tags",
            "filters",
            "channel_ids",
            "mention",
        },
        ctx,
    )
    route_id = _require_identifier(obj.get("id"), f"{ctx}.id")
    enabled = _require_bool(obj.get("enabled", True), f"{ctx}.enabled")
    source_id = _require_identifier(obj.get("source_id"), f"{ctx}.source_id")
    if source_id not in known_source_ids:
        raise ConfigError(
            f"{ctx}.source_id: unknown source '{source_id}' (not declared in sources)"
        )
    group_keys = _require_str_list(
        obj.get("group_keys", ["*"]), f"{ctx}.group_keys", allow_empty=False
    )
    tags = _require_str_list(obj.get("tags", ["*"]), f"{ctx}.tags", allow_empty=False)
    raw_filters = _require_list(obj.get("filters", []), f"{ctx}.filters")
    filters = tuple(
        _parse_filter_rule(item, f"{ctx}.filters[{i}]") for i, item in enumerate(raw_filters)
    )
    channel_ids = _require_str_list(
        obj.get("channel_ids"), f"{ctx}.channel_ids", allow_empty=False
    )
    seen_ch: set[str] = set()
    for ch_id in channel_ids:
        if ch_id not in known_channel_ids:
            raise ConfigError(
                f"{ctx}.channel_ids: unknown channel '{ch_id}' (not declared in channels)"
            )
        if ch_id in seen_ch:
            raise ConfigError(f"{ctx}.channel_ids: duplicate channel '{ch_id}' in route")
        seen_ch.add(ch_id)
    mention = _require_str(obj.get("mention", ""), f"{ctx}.mention", allow_empty=True)
    return RouteConfig(
        id=route_id,
        enabled=enabled,
        source_id=source_id,
        group_keys=group_keys,
        tags=tags,
        filters=filters,
        channel_ids=channel_ids,
        mention=mention,
    )


# ---------------------------------------------------------------------------
# Public loaders
# ---------------------------------------------------------------------------


def load_source_file(path: str | Path) -> SourceConfig:
    """Load and strictly validate a standalone source JSON file."""
    file_path = Path(path)
    raw = _read_json_object(file_path, f"source({file_path.name})")
    return parse_source_dict(raw, ctx=f"source({file_path.name})")


def load_channel_file(path: str | Path) -> ChannelConfig:
    """Load and strictly validate a standalone channel JSON file."""
    file_path = Path(path)
    raw = _read_json_object(file_path, f"channel({file_path.name})")
    return parse_channel_dict(raw, ctx=f"channel({file_path.name})")


def load_config_dict(
    raw: dict[str, Any],
    *,
    base_dir: Path | None = None,
    config_path: Path | None = None,
) -> NotifierConfig:
    """Validate and parse a root notifier configuration dictionary."""
    obj = _require_dict(raw, "root")
    _reject_unknown_keys(
        obj,
        {"runtime", "server", "sources", "channels", "routes"},
        "root",
    )
    resolve_dir = base_dir if base_dir is not None else Path.cwd()

    runtime = _parse_runtime(obj.get("runtime", {}))
    server = _parse_server(obj.get("server", {}))

    if "sources" not in obj:
        raise ConfigError("root: missing required key 'sources'")
    if "channels" not in obj:
        raise ConfigError("root: missing required key 'channels'")
    if "routes" not in obj:
        raise ConfigError("root: missing required key 'routes'")

    raw_sources = _require_list(obj["sources"], "sources")
    sources: list[SourceConfig] = []
    source_ids: set[str] = set()
    for i, entry in enumerate(raw_sources):
        resolved = _resolve_modular_entry(entry, resolve_dir, f"sources[{i}]")
        src = parse_source_dict(resolved, ctx=f"sources[{i}]")
        if src.id in source_ids:
            raise ConfigError(f"sources[{i}].id: duplicate source id '{src.id}'")
        source_ids.add(src.id)
        sources.append(src)

    raw_channels = _require_list(obj["channels"], "channels")
    channels: list[ChannelConfig] = []
    channel_ids: set[str] = set()
    for i, entry in enumerate(raw_channels):
        resolved = _resolve_modular_entry(entry, resolve_dir, f"channels[{i}]")
        ch = parse_channel_dict(resolved, ctx=f"channels[{i}]")
        if ch.id in channel_ids:
            raise ConfigError(f"channels[{i}].id: duplicate channel id '{ch.id}'")
        channel_ids.add(ch.id)
        channels.append(ch)

    raw_routes = _require_list(obj["routes"], "routes")
    routes: list[RouteConfig] = []
    route_ids: set[str] = set()
    for i, entry in enumerate(raw_routes):
        route = _parse_route(entry, f"routes[{i}]", source_ids, channel_ids)
        if route.id in route_ids:
            raise ConfigError(f"routes[{i}].id: duplicate route id '{route.id}'")
        route_ids.add(route.id)
        routes.append(route)

    return NotifierConfig(
        runtime=runtime,
        server=server,
        sources=tuple(sources),
        channels=tuple(channels),
        routes=tuple(routes),
        config_path=config_path,
    )


def load_config(path: str | Path) -> NotifierConfig:
    """Load and strictly validate a root notifier JSON configuration file."""
    cfg_path = Path(path)
    raw = _read_json_object(cfg_path, f"config({cfg_path})")
    return load_config_dict(raw, base_dir=cfg_path.parent, config_path=cfg_path)


# ---------------------------------------------------------------------------
# Auto-bootstrap & workspace initialization helpers
# ---------------------------------------------------------------------------


def default_templates_dir() -> Path:
    """Return the default repository templates/configs directory."""
    return Path(__file__).resolve().parents[2] / "templates" / "configs"


def _load_template_bytes(
    rel_path: str,
    templates_dir: Path | None,
    fallback_obj: dict[str, Any] | None,
) -> bytes | None:
    tdir = templates_dir if templates_dir is not None else default_templates_dir()
    candidate = tdir / rel_path
    if candidate.is_file():
        return candidate.read_bytes()
    if fallback_obj is not None:
        return (json.dumps(fallback_obj, indent=2) + "\n").encode("utf-8")
    return None


def _write_template_file(
    dest: Path,
    content: bytes,
    *,
    force: bool,
    created: list[Path],
    overwritten: list[Path],
    skipped: list[Path],
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if not force:
            skipped.append(dest)
            return
        dest.write_bytes(content)
        overwritten.append(dest)
        return
    dest.write_bytes(content)
    created.append(dest)


def bootstrap_minimal_config(
    config_path: str | Path = DEFAULT_CONFIG_PATH,
    *,
    templates_dir: Path | None = None,
) -> bool:
    """Create a minimal empty notifier.json if it does not already exist.

    Returns True when the file was created, False when it already existed.
    Never overwrites existing user configuration.
    """
    cfg_path = Path(config_path)
    if cfg_path.exists():
        return False
    payload = _load_template_bytes("notifier.json", templates_dir, EMBEDDED_NOTIFIER_TEMPLATE)
    assert payload is not None
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_bytes(payload)
    return True


def _entry_matches_id_or_path(
    entry: Any,
    base_dir: Path,
    target_id: str,
    target_config_path: str,
) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("id") == target_id:
        return True
    cfg_ref = entry.get("config_path")
    if isinstance(cfg_ref, str):
        norm_ref = Path(cfg_ref).as_posix().lstrip("./")
        norm_target = Path(target_config_path).as_posix().lstrip("./")
        if norm_ref == norm_target:
            return True
        ref_path = (base_dir / cfg_ref) if not Path(cfg_ref).is_absolute() else Path(cfg_ref)
        if ref_path.is_file():
            try:
                loaded = json.loads(ref_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded.get("id") == target_id:
                    return True
            except (OSError, json.JSONDecodeError):
                pass
    return False


def init_config_workspace(
    config_path: str | Path = DEFAULT_CONFIG_PATH,
    *,
    with_demo: bool = False,
    copy_examples: bool = False,
    force: bool = False,
    templates_dir: Path | None = None,
) -> InitResult:
    """Initialize local gitignored configuration files safely and idempotently.

    - Without --force, existing files are never overwritten.
    - With --with-demo, registers demo_synthetic + console + demo_route inside
      an existing or newly created notifier.json without overwriting user entries
      and without creating duplicates across repeated runs.
    """
    cfg_path = Path(config_path)
    cfg_dir = cfg_path.parent
    created: list[Path] = []
    overwritten: list[Path] = []
    skipped: list[Path] = []

    notifier_bytes = _load_template_bytes(
        "notifier.json", templates_dir, EMBEDDED_NOTIFIER_TEMPLATE
    )
    assert notifier_bytes is not None
    _write_template_file(
        cfg_path,
        notifier_bytes,
        force=force,
        created=created,
        overwritten=overwritten,
        skipped=skipped,
    )

    # Always provide the generic console channel template
    console_bytes = _load_template_bytes(
        "channels/console.json", templates_dir, EMBEDDED_CONSOLE_CHANNEL_TEMPLATE
    )
    assert console_bytes is not None
    _write_template_file(
        cfg_dir / "channels" / "console.json",
        console_bytes,
        force=force,
        created=created,
        overwritten=overwritten,
        skipped=skipped,
    )

    if with_demo:
        demo_bytes = _load_template_bytes(
            "sources/demo_synthetic.json",
            templates_dir,
            EMBEDDED_DEMO_SYNTHETIC_SOURCE_TEMPLATE,
        )
        assert demo_bytes is not None
        _write_template_file(
            cfg_dir / "sources" / "demo_synthetic.json",
            demo_bytes,
            force=force,
            created=created,
            overwritten=overwritten,
            skipped=skipped,
        )

    if copy_examples:
        example_specs: list[tuple[str, dict[str, Any] | None]] = [
            ("channels/discord_example.json", EMBEDDED_DISCORD_CHANNEL_TEMPLATE),
            ("sources/example_http_poller.json", EMBEDDED_HTTP_POLLER_TEMPLATE),
            ("sources/example_webhook_receiver.json", EMBEDDED_WEBHOOK_RECEIVER_TEMPLATE),
        ]
        # Copy all additional example files shipped in templates/configs/sources|channels
        tdir = templates_dir if templates_dir is not None else default_templates_dir()
        for sub in ("channels", "sources"):
            sub_dir = tdir / sub
            if sub_dir.is_dir():
                discovered = sorted(
                    set(sub_dir.glob("example_*.json")) | set(sub_dir.glob("*_example.json"))
                )
                for template_file in discovered:
                    rel = f"{sub}/{template_file.name}"
                    if all(spec[0] != rel for spec in example_specs):
                        example_specs.append((rel, None))

        for rel_path, fallback in example_specs:
            content = _load_template_bytes(rel_path, templates_dir, fallback)
            if content is not None:
                _write_template_file(
                    cfg_dir / rel_path,
                    content,
                    force=force,
                    created=created,
                    overwritten=overwritten,
                    skipped=skipped,
                )

    updated_notifier = False
    demo_registered = False
    if with_demo:
        raw_cfg = _read_json_object(cfg_path, f"config({cfg_path})")
        sources = _require_list(raw_cfg.get("sources", []), "sources")
        channels = _require_list(raw_cfg.get("channels", []), "channels")
        routes = _require_list(raw_cfg.get("routes", []), "routes")

        changed = False
        if not any(
            _entry_matches_id_or_path(e, cfg_dir, "demo_synthetic", "sources/demo_synthetic.json")
            for e in sources
        ):
            sources.append({"config_path": "sources/demo_synthetic.json"})
            changed = True

        if not any(
            _entry_matches_id_or_path(e, cfg_dir, "console", "channels/console.json")
            for e in channels
        ):
            channels.append({"config_path": "channels/console.json"})
            changed = True

        if not any(isinstance(r, dict) and r.get("id") == "demo_route" for r in routes):
            routes.append(copy.deepcopy(_DEMO_ROUTE_ENTRY))
            changed = True

        if changed:
            raw_cfg["sources"] = sources
            raw_cfg["channels"] = channels
            raw_cfg["routes"] = routes
            # Validate before persisting to guarantee we never write invalid JSON
            load_config_dict(raw_cfg, base_dir=cfg_dir, config_path=cfg_path)
            cfg_path.write_text(json.dumps(raw_cfg, indent=2) + "\n", encoding="utf-8")
            updated_notifier = True
        demo_registered = True

    return InitResult(
        config_path=cfg_path,
        created_files=tuple(created),
        overwritten_files=tuple(overwritten),
        skipped_files=tuple(skipped),
        updated_notifier_json=updated_notifier,
        demo_registered=demo_registered,
    )
