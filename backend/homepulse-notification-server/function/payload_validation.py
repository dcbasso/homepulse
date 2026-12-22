"""Validation of measurements sent by the Rust client to the Ingest API.

The client runs on devices outside our control and authenticates with a
long-lived API key, so anyone holding a key could otherwise write arbitrary
values into a household's Firestore data. Every field is validated and
size-capped here before `ingest.py` persists it, and the resulting document
shapes match what the SPA and the outage checker already read.
"""

from __future__ import annotations

import ipaddress
import math
from datetime import datetime, timedelta, timezone
from typing import Any

# Value stored when a client could not resolve one of its public IPs (same
# placeholder the Rust client has always sent).
UNKNOWN_IP = "unknown"

# Upper bounds that reject obviously corrupt or malicious measurements.
MAX_SPEED_MBPS = 100_000.0
MAX_LATENCY_MS = 600_000.0
MAX_PERCENT = 100.0
MAX_TEXT_LENGTH = 300
MAX_URL_LENGTH = 500

# A speedtest timestamp supplied by the client is trusted only inside this
# window around the server clock; otherwise the server time is used, so a
# device with a wrong clock cannot back-date or future-date measurements.
MAX_CLIENT_CLOCK_SKEW = timedelta(minutes=5)
MAX_SPEEDTEST_AGE = timedelta(hours=2)

# Numeric speedtest fields and the largest value each one accepts.
SPEEDTEST_NUMERIC_LIMITS: dict[str, float] = {
    "download_mbps": MAX_SPEED_MBPS,
    "upload_mbps": MAX_SPEED_MBPS,
    "ping_ms": MAX_LATENCY_MS,
    "jitter_ms": MAX_LATENCY_MS,
    "packet_loss_pct": MAX_PERCENT,
}

# Free-text speedtest fields and the maximum number of characters kept.
SPEEDTEST_TEXT_LIMITS: dict[str, int] = {
    "server": MAX_TEXT_LENGTH,
    "isp": MAX_TEXT_LENGTH,
    "result_url": MAX_URL_LENGTH,
}


class PayloadValidationError(ValueError):
    """Raised when an ingest payload is malformed or out of range."""


def build_heartbeat_document(payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Builds a heartbeat document stamped with the server time.

    Args:
        payload: Decoded JSON body with optional `external_ip_v4`/`external_ip_v6`.
        now: Current UTC time.

    Returns:
        The Firestore document fields. Invalid or missing IPs become UNKNOWN_IP.
    """
    return {
        "timestamp": now,
        "external_ip_v4": clean_ip(payload.get("external_ip_v4"), expected_version=4),
        "external_ip_v6": clean_ip(payload.get("external_ip_v6"), expected_version=6),
    }


def build_speedtest_document(payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Builds a speedtest result document from a validated payload.

    Args:
        payload: Decoded JSON body with the measurement fields.
        now: Current UTC time.

    Returns:
        The Firestore document fields.

    Raises:
        PayloadValidationError: If a required measurement is missing, not
            numeric, or out of range.
    """
    document: dict[str, Any] = {"timestamp": resolve_measurement_time(payload.get("timestamp"), now)}
    for key, maximum in SPEEDTEST_NUMERIC_LIMITS.items():
        document[key] = clean_number(payload, key, maximum)
    for key, max_length in SPEEDTEST_TEXT_LIMITS.items():
        document[key] = clean_text(payload.get(key), max_length)
    document["external_ip_v4"] = clean_ip(payload.get("external_ip_v4"), expected_version=4)
    document["external_ip_v6"] = clean_ip(payload.get("external_ip_v6"), expected_version=6)
    return document


def clean_ip(value: Any, expected_version: int) -> str:
    """Returns a normalized IP of the expected family, or `UNKNOWN_IP`.

    Args:
        value: Raw value from the payload.
        expected_version: 4 or 6.

    Returns:
        The canonical IP string, or UNKNOWN_IP when missing or invalid.
    """
    if not isinstance(value, str):
        return UNKNOWN_IP
    try:
        parsed = ipaddress.ip_address(value.strip())
    except ValueError:
        return UNKNOWN_IP
    return str(parsed) if parsed.version == expected_version else UNKNOWN_IP


def clean_number(payload: dict[str, Any], key: str, maximum: float) -> float:
    """Reads a required, finite, non-negative number bounded by `maximum`.

    Args:
        payload: Decoded JSON body.
        key: Field name to read.
        maximum: Largest accepted value.

    Returns:
        The value as a float.

    Raises:
        PayloadValidationError: If the field is missing, not numeric, or out of range.
    """
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PayloadValidationError(f"Field '{key}' must be a number")
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > maximum:
        raise PayloadValidationError(f"Field '{key}' is out of range")
    return number


def clean_text(value: Any, max_length: int) -> str:
    """Returns a trimmed string truncated to `max_length` (empty for non-strings).

    Args:
        value: Raw value from the payload.
        max_length: Maximum number of characters kept.

    Returns:
        The cleaned string.
    """
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_length]


def resolve_measurement_time(value: Any, now: datetime) -> datetime:
    """Uses the client's measurement time only when it is plausible.

    Args:
        value: Raw ISO-8601 timestamp from the payload (optional).
        now: Current UTC time.

    Returns:
        The client timestamp in UTC if it lies within the accepted window
        around `now`, otherwise `now`.
    """
    if not isinstance(value, str):
        return now
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return now
    if parsed.tzinfo is None:
        return now
    parsed = parsed.astimezone(timezone.utc)
    if now - MAX_SPEEDTEST_AGE <= parsed <= now + MAX_CLIENT_CLOCK_SKEW:
        return parsed
    return now
