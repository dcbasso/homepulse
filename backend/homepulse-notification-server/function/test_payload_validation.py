"""Tests for payload_validation.py and its use by ingest.py's endpoints.

The Rust client is outside our control and authenticates with a long-lived
API key, so these tests pin down that malformed or hostile measurements are
rejected or neutralized before anything is written to Firestore.
"""

import math
from datetime import datetime, timedelta, timezone

import pytest

import ingest
import payload_validation
from payload_validation import PayloadValidationError

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def _valid_speedtest_payload(**overrides) -> dict:
    payload = {
        "download_mbps": 512.3,
        "upload_mbps": 256,
        "ping_ms": 8.5,
        "jitter_ms": 1.2,
        "packet_loss_pct": 0,
        "server": "Example - City, Country",
        "isp": "Example ISP",
        "result_url": "https://www.speedtest.net/result/c/123",
        "external_ip_v4": "203.0.113.5",
        "external_ip_v6": "2001:db8::1",
    }
    payload.update(overrides)
    return payload


def test_heartbeat_keeps_valid_ips_and_uses_server_time():
    document = payload_validation.build_heartbeat_document(
        {"external_ip_v4": " 203.0.113.5 ", "external_ip_v6": "2001:DB8::1", "timestamp": "2000-01-01T00:00:00Z"},
        NOW,
    )
    assert document == {"timestamp": NOW, "external_ip_v4": "203.0.113.5", "external_ip_v6": "2001:db8::1"}


@pytest.mark.parametrize("value", [None, 42, "not-an-ip", "2001:db8::1", "<script>", "x" * 10_000])
def test_heartbeat_replaces_invalid_ipv4_with_unknown(value):
    document = payload_validation.build_heartbeat_document({"external_ip_v4": value}, NOW)
    assert document["external_ip_v4"] == payload_validation.UNKNOWN_IP


def test_heartbeat_rejects_ipv4_in_ipv6_field():
    document = payload_validation.build_heartbeat_document({"external_ip_v6": "203.0.113.5"}, NOW)
    assert document["external_ip_v6"] == payload_validation.UNKNOWN_IP


def test_speedtest_accepts_valid_payload():
    document = payload_validation.build_speedtest_document(_valid_speedtest_payload(), NOW)
    assert document["download_mbps"] == 512.3
    assert document["upload_mbps"] == 256.0
    assert document["external_ip_v6"] == "2001:db8::1"
    assert document["timestamp"] == NOW


@pytest.mark.parametrize("field", list(payload_validation.SPEEDTEST_NUMERIC_LIMITS))
def test_speedtest_requires_every_numeric_field(field):
    payload = _valid_speedtest_payload()
    del payload[field]
    with pytest.raises(PayloadValidationError):
        payload_validation.build_speedtest_document(payload, NOW)


@pytest.mark.parametrize("value", [-1, math.nan, math.inf, 1e12, True, "100", None])
def test_speedtest_rejects_out_of_range_or_non_numeric_values(value):
    with pytest.raises(PayloadValidationError):
        payload_validation.build_speedtest_document(_valid_speedtest_payload(download_mbps=value), NOW)


def test_speedtest_rejects_packet_loss_above_100_percent():
    with pytest.raises(PayloadValidationError):
        payload_validation.build_speedtest_document(_valid_speedtest_payload(packet_loss_pct=100.5), NOW)


def test_speedtest_truncates_long_text_and_blanks_non_strings():
    document = payload_validation.build_speedtest_document(
        _valid_speedtest_payload(server="s" * 5_000, isp={"nested": "object"}, result_url="u" * 5_000), NOW
    )
    assert len(document["server"]) == payload_validation.MAX_TEXT_LENGTH
    assert document["isp"] == ""
    assert len(document["result_url"]) == payload_validation.MAX_URL_LENGTH


def test_speedtest_text_fields_are_optional():
    payload = _valid_speedtest_payload()
    for field in payload_validation.SPEEDTEST_TEXT_LIMITS:
        del payload[field]
    document = payload_validation.build_speedtest_document(payload, NOW)
    assert all(document[field] == "" for field in payload_validation.SPEEDTEST_TEXT_LIMITS)


def test_measurement_time_uses_recent_client_timestamp():
    measured_at = NOW - timedelta(minutes=3)
    resolved = payload_validation.resolve_measurement_time(measured_at.isoformat().replace("+00:00", "Z"), NOW)
    assert resolved == measured_at


@pytest.mark.parametrize(
    "value",
    [
        None,
        12345,
        "not-a-date",
        "2026-12-21T11:55:00",  # no timezone
        (NOW - timedelta(hours=3)).isoformat(),  # too old
        (NOW + timedelta(minutes=10)).isoformat(),  # in the future
    ],
)
def test_measurement_time_falls_back_to_server_time(value):
    assert payload_validation.resolve_measurement_time(value, NOW) == NOW


class _FakeRequest:
    """Minimal request with a fixed JSON body, method and headers."""

    def __init__(self, body, method="POST"):
        self.method = method
        self.headers = {}
        self._body = body

    def get_json(self, silent=False):
        return self._body


class _RecordingCollection:
    """Records documents written through `.document().set()`."""

    def __init__(self, writes: list):
        self._writes = writes

    def document(self, *_args):
        return self

    def collection(self, _name):
        return self

    def set(self, data):
        self._writes.append(data)


class _RecordingDb:
    def __init__(self):
        self.writes = []

    def collection(self, _name):
        return _RecordingCollection(self.writes)


@pytest.fixture
def recording_db(monkeypatch):
    db = _RecordingDb()
    monkeypatch.setattr(ingest, "_get_firestore_client", lambda: db)
    monkeypatch.setattr(ingest, "_authenticate", lambda request, db: ("house-1", None))
    return db


def test_ingest_speedtest_returns_400_and_writes_nothing_for_invalid_payload(recording_db):
    body, status = ingest.ingest_speedtest(_FakeRequest(_valid_speedtest_payload(ping_ms=-5)))
    assert status == 400
    assert "ping_ms" in body["error"]
    assert recording_db.writes == []


def test_ingest_speedtest_writes_validated_document(recording_db):
    _, status = ingest.ingest_speedtest(_FakeRequest(_valid_speedtest_payload(external_ip_v4="bogus")))
    assert status == 201
    assert recording_db.writes[0]["external_ip_v4"] == payload_validation.UNKNOWN_IP


def test_ingest_heartbeat_tolerates_non_object_body(recording_db):
    _, status = ingest.ingest_heartbeat(_FakeRequest(["not", "an", "object"]))
    assert status == 201
    assert recording_db.writes[0]["external_ip_v4"] == payload_validation.UNKNOWN_IP
