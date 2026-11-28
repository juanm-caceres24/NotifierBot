"""Secret resolution and redaction utilities for logs and error messages."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED = "**REDACTED**"

_WEBHOOK_PATH_RE = re.compile(r"(/webhooks/[^/]+)/([^/?#]+)", re.IGNORECASE)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.IGNORECASE)
_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "key",
        "secret",
        "auth",
        "password",
        "passwd",
        "apikey",
        "api_key",
        "access_token",
        "webhook_token",
        "sig",
        "signature",
    }
)


class SecretResolutionError(RuntimeError):
    """Raised when a required secret environment variable or value is missing."""


def mask_secret(value: str) -> str:
    """Return a redacted placeholder for any non-empty secret string."""
    if not value:
        return ""
    return REDACTED


def mask_url(url: str) -> str:
    """Mask webhook tokens, credentials in userinfo, and sensitive query parameters."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED

    netloc = parts.netloc
    if "@" in netloc:
        _, host_part = netloc.rsplit("@", 1)
        netloc = f"{REDACTED}@{host_part}"

    path = _WEBHOOK_PATH_RE.sub(rf"\1/{REDACTED}", parts.path)

    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        masked_pairs = [
            (k, REDACTED if k.lower() in _SENSITIVE_QUERY_KEYS else v)
            for k, v in pairs
        ]
        query = urlencode(masked_pairs, safe="*")

    return urlunsplit((parts.scheme, netloc, path, query, ""))


def mask_urls_in_text(text: str) -> str:
    """Mask every HTTP/HTTPS URL embedded inside a log or error message."""
    if not text:
        return ""
    return _URL_IN_TEXT_RE.sub(lambda match: mask_url(match.group(0)), text)


def sanitize_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Replace known secret values and mask webhook URLs inside text."""
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, REDACTED)
    return mask_urls_in_text(cleaned)


def resolve_secret_value(env_name: str, direct_value: str, label: str) -> str:
    """Resolve a secret from an environment variable or direct config value."""
    if env_name:
        value = os.environ.get(env_name, "").strip()
        if not value:
            raise SecretResolutionError(
                f"Environment variable '{env_name}' is not set or empty for {label}"
            )
        return value
    value = direct_value.strip()
    if not value:
        raise SecretResolutionError(f"Missing secret value for {label}")
    return value


def resolve_auth_header(
    auth_header: str,
    auth_token_env: str,
    auth_scheme: str = "",
    *,
    label: str = "HTTP request",
) -> tuple[str, str] | None:
    """Resolve an optional (header_name, header_value) pair from environment variables."""
    if not auth_header and not auth_token_env:
        return None
    if not auth_header or not auth_token_env:
        raise SecretResolutionError(
            f"Incomplete auth configuration for {label}: both auth_header and auth_token_env are required"
        )
    token = os.environ.get(auth_token_env, "").strip()
    if not token:
        raise SecretResolutionError(
            f"Environment variable '{auth_token_env}' is not set or empty for {label}"
        )
    header_value = f"{auth_scheme} {token}" if auth_scheme else token
    return auth_header, header_value
