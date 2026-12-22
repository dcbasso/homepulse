"""Tests for per-household DDNS (ddns.py and main.update_ddns, ADR 0012).

Uses an in-memory DNS provider and Firestore stand-in, so no Cloudflare,
Cloud DNS or emulator is needed.
"""

import hashlib

import pytest

import ddns
import main
from fake_firestore import FakeDb

SETTINGS = ddns.DdnsSettings(provider=ddns.PROVIDER_CLOUDFLARE, base_domain="example.com",
                             cloudflare_zone_id="z", cloudflare_api_token="t")
API_KEY = "hpk_h1_secret"


class FakeDnsProvider(ddns.DnsProvider):
    """Records DNS state and counts writes."""

    def __init__(self):
        self.records: dict[tuple[str, str], str] = {}
        self.writes = 0

    def get_record(self, fqdn, record_type):
        return self.records.get((fqdn, record_type))

    def upsert_record(self, fqdn, record_type, value, ttl):
        self.records[(fqdn, record_type)] = value
        self.writes += 1

    def delete_record(self, fqdn, record_type):
        self.records.pop((fqdn, record_type), None)


class FailingDnsProvider(FakeDnsProvider):
    """Provider whose every call fails, like an expired Cloudflare token."""

    def get_record(self, fqdn, record_type):
        raise ddns.DdnsProviderError("boom")

    def delete_record(self, fqdn, record_type):
        raise ddns.DdnsProviderError("boom")


def _household(permissions=None, status="active"):
    return {
        "name": "Home",
        "status": status,
        "api_keys": [{"hash": hashlib.sha256(API_KEY.encode()).hexdigest()}],
        "permissions": permissions or {},
    }


def _store(permissions=None):
    return {
        "households/h1": _household(permissions),
        "households/h1/members/u-owner": {"uid": "u-owner", "email": "owner@example.com", "role": "owner"},
        "households/h1/members/u-member": {"uid": "u-member", "email": "member@example.com", "role": "member"},
        "households/h2": _household({"ddns": True}),
    }


def _sync(db, provider, household_id="h1", subdomain=None, ipv4=None, ipv6=None, **kwargs):
    return ddns.sync_household_record(db, provider, SETTINGS, household_id, subdomain, ipv4, ipv6,
                                      source=ddns.SOURCE_WEB, **kwargs)


# --- settings and validation -------------------------------------------------

def test_settings_default_to_disabled():
    settings = ddns.load_settings({})
    assert settings.active is False
    assert settings.provider == ddns.PROVIDER_NONE


def test_settings_parse_env_and_clamp_values():
    settings = ddns.load_settings({
        "DDNS_PROVIDER": " Cloudflare ",
        "DDNS_BASE_DOMAIN": "Example.COM.",
        "DDNS_TTL": "5",
        "DDNS_INTERVAL_MINUTES": "7",
        "DDNS_RESERVED_SUBDOMAINS": "Family, ,office",
        "CLOUDFLARE_PROXIED": "true",
    })
    assert settings.active
    assert settings.base_domain == "example.com"
    assert settings.ttl == ddns.MIN_TTL
    assert settings.interval_minutes == ddns.DEFAULT_INTERVAL_MINUTES
    assert {"family", "office", "www"} <= set(settings.reserved_subdomains)
    assert settings.cloudflare_proxied is True


def test_provider_requires_configuration():
    with pytest.raises(ddns.DdnsValidationError):
        ddns.build_dns_provider(ddns.DdnsSettings(), "project")
    with pytest.raises(ddns.DdnsValidationError):
        ddns.build_dns_provider(ddns.DdnsSettings(provider="cloudflare", base_domain="example.com"), "project")


@pytest.mark.parametrize("label", ["", "-home", "home-", "Home_1", "a" * 64, "my.home", None])
def test_invalid_subdomains_are_rejected(label):
    with pytest.raises(ddns.DdnsValidationError):
        ddns.validate_subdomain(label, (), exempt_from_reserved=False)


def test_reserved_subdomains_only_for_super_admin():
    with pytest.raises(ddns.DdnsValidationError):
        ddns.validate_subdomain("www", SETTINGS.reserved_subdomains, exempt_from_reserved=False)
    assert ddns.validate_subdomain("WWW", SETTINGS.reserved_subdomains, exempt_from_reserved=True) == "www"


def test_ip_family_is_enforced():
    assert ddns.validate_ip(" 203.0.113.9 ", 4) == "203.0.113.9"
    assert ddns.validate_ip("", 6) is None
    with pytest.raises(ddns.DdnsValidationError):
        ddns.validate_ip("2001:db8::1", 4)
    with pytest.raises(ddns.DdnsValidationError):
        ddns.validate_ip("not-an-ip", 6)


@pytest.mark.parametrize("value", [5, 180, 240, 720])
def test_valid_intervals_up_to_twelve_hours_are_accepted(value):
    assert ddns.validate_interval_minutes(value) == value


@pytest.mark.parametrize("value", [7, 0, 750, 1440, "30", 30.0, True, None])
def test_invalid_intervals_are_rejected(value):
    with pytest.raises(ddns.DdnsValidationError):
        ddns.validate_interval_minutes(value)


def test_status_uses_default_interval_until_household_chooses_one():
    db = FakeDb(_store())
    assert ddns.get_status(db, "h1", SETTINGS)["interval_minutes"] == ddns.DEFAULT_INTERVAL_MINUTES

    ddns.set_interval_minutes(db, "h1", 15)

    status = ddns.get_status(db, "h1", SETTINGS)
    assert status["interval_minutes"] == 15
    assert status["allowed_interval_minutes"] == list(ddns.ALLOWED_INTERVAL_MINUTES)


def test_sync_keeps_chosen_interval_and_reports_it():
    db, provider = FakeDb(_store()), FakeDnsProvider()
    ddns.set_interval_minutes(db, "h1", 90)

    result = _sync(db, provider, subdomain="myhome", ipv4="203.0.113.1")

    assert result["interval_minutes"] == 90
    assert db.store["households/h1/ddns/current"]["interval_minutes"] == 90


def test_release_resets_interval_to_default():
    db, provider = FakeDb(_store()), FakeDnsProvider()
    ddns.set_interval_minutes(db, "h1", 5)
    _sync(db, provider, subdomain="myhome", ipv4="203.0.113.1")

    ddns.release_household_ddns(db, provider, "h1")

    assert ddns.get_status(db, "h1", SETTINGS)["interval_minutes"] == ddns.DEFAULT_INTERVAL_MINUTES


# --- sync and release --------------------------------------------------------

def test_first_sync_creates_records_and_reservation():
    db, provider = FakeDb(_store()), FakeDnsProvider()
    result = _sync(db, provider, subdomain="myhome", ipv4="203.0.113.1", ipv6="2001:db8::1")

    assert result["status"] == ddns.STATUS_UPDATED
    assert result["fqdn"] == "myhome.example.com"
    assert provider.records == {("myhome.example.com", "A"): "203.0.113.1",
                                ("myhome.example.com", "AAAA"): "2001:db8::1"}
    assert db.store["ddns_subdomains/myhome"]["household_id"] == "h1"
    assert len([p for p in db.store if p.startswith("households/h1/ddns_history/")]) == 1


def test_unchanged_ip_does_not_write_dns_or_history():
    db, provider = FakeDb(_store()), FakeDnsProvider()
    _sync(db, provider, subdomain="myhome", ipv4="203.0.113.1")
    writes = provider.writes

    result = _sync(db, provider, ipv4="203.0.113.1")

    assert result["status"] == ddns.STATUS_UNCHANGED
    assert provider.writes == writes
    assert len([p for p in db.store if p.startswith("households/h1/ddns_history/")]) == 1


def test_ip_change_keeps_other_family():
    db, provider = FakeDb(_store()), FakeDnsProvider()
    _sync(db, provider, subdomain="myhome", ipv4="203.0.113.1", ipv6="2001:db8::1")
    result = _sync(db, provider, ipv4="203.0.113.2")
    assert (result["ipv4"], result["ipv6"]) == ("203.0.113.2", "2001:db8::1")


def test_subdomain_is_required_before_first_update():
    with pytest.raises(ddns.DdnsValidationError):
        _sync(FakeDb(_store()), FakeDnsProvider(), ipv4="203.0.113.1")


def test_at_least_one_ip_is_required():
    with pytest.raises(ddns.DdnsValidationError):
        _sync(FakeDb(_store()), FakeDnsProvider(), subdomain="myhome")


def test_subdomain_of_another_household_conflicts():
    db, provider = FakeDb(_store()), FakeDnsProvider()
    _sync(db, provider, household_id="h2", subdomain="myhome", ipv4="198.51.100.1")
    with pytest.raises(ddns.DdnsConflictError):
        _sync(db, provider, subdomain="myhome", ipv4="203.0.113.1")
    assert provider.records[("myhome.example.com", "A")] == "198.51.100.1"


def test_rename_moves_records_and_frees_old_label():
    db, provider = FakeDb(_store()), FakeDnsProvider()
    _sync(db, provider, subdomain="old", ipv4="203.0.113.1")
    _sync(db, provider, subdomain="new")

    assert ("old.example.com", "A") not in provider.records
    assert provider.records[("new.example.com", "A")] == "203.0.113.1"
    assert "ddns_subdomains/old" not in db.store
    assert db.store["ddns_subdomains/new"]["household_id"] == "h1"


def test_release_removes_everything():
    db, provider = FakeDb(_store()), FakeDnsProvider()
    _sync(db, provider, subdomain="myhome", ipv4="203.0.113.1")

    result = ddns.release_household_ddns(db, provider, "h1")

    assert result["deleted_fqdn"] == "myhome.example.com"
    assert provider.records == {}
    assert not any(p.startswith(("ddns_subdomains/", "households/h1/ddns")) for p in db.store)


def test_release_does_not_free_a_label_owned_by_someone_else():
    db = FakeDb(_store())
    db.store["households/h1/ddns/current"] = {"subdomain": "shared", "fqdn": "shared.example.com"}
    db.store["ddns_subdomains/shared"] = {"household_id": "h2"}
    ddns.release_household_ddns(db, None, "h1")
    assert db.store["ddns_subdomains/shared"] == {"household_id": "h2"}


# --- update_ddns endpoint ----------------------------------------------------

class FakeRequest:
    """Minimal Flask-like request."""

    def __init__(self, method="POST", body=None, headers=None, args=None):
        self.method = method
        self.headers = headers or {}
        self.args = args or {}
        self.remote_addr = "203.0.113.50"
        self._body = body

    def get_json(self, silent=False):
        return self._body


@pytest.fixture
def endpoint(monkeypatch):
    """Wires update_ddns to fakes; returns (db, provider, call_as)."""
    db, provider = FakeDb(_store({"ddns": True})), FakeDnsProvider()
    monkeypatch.setattr(main, "_get_firestore_client", lambda: db)
    monkeypatch.setattr(main.ddns, "load_settings", lambda env=None: SETTINGS)
    monkeypatch.setattr(main.ddns, "build_dns_provider", lambda settings, project: provider)
    monkeypatch.setattr(main, "SUPER_ADMIN_EMAIL", "admin@example.com")

    def call_as(uid, email):
        monkeypatch.setattr(main, "_verify_firebase_token", lambda request: {"sub": uid, "email": email})

    call_as("u-owner", "owner@example.com")
    return db, provider, call_as


def test_owner_sets_hostname_with_browser_ip(endpoint):
    db, provider, _ = endpoint
    body, status, _ = main.update_ddns(FakeRequest(body={"household_id": "h1", "subdomain": "myhome", "use_caller_ip": True}))
    assert status == 200
    assert body["fqdn"] == "myhome.example.com"
    assert provider.records[("myhome.example.com", "A")] == "203.0.113.50"


def test_plain_member_cannot_rename_or_release(endpoint):
    _, _, call_as = endpoint
    call_as("u-member", "member@example.com")
    _, status, _ = main.update_ddns(FakeRequest(body={"household_id": "h1", "subdomain": "x", "ipv4": "203.0.113.1"}))
    assert status == 403
    _, status, _ = main.update_ddns(FakeRequest(body={"household_id": "h1", "action": "release"}))
    assert status == 403


def test_non_member_is_forbidden(endpoint):
    _, _, call_as = endpoint
    call_as("stranger", "stranger@example.com")
    _, status, _ = main.update_ddns(FakeRequest(method="GET", args={"household_id": "h1"}))
    assert status == 403


def test_household_without_permission_is_forbidden(endpoint):
    db, _, _ = endpoint
    db.store["households/h1"]["permissions"] = {}
    body, status, _ = main.update_ddns(FakeRequest(method="GET", args={"household_id": "h1"}))
    assert (body, status) == ({"error": "DDNS not permitted"}, 403)


def test_client_updates_ip_with_api_key_but_cannot_rename(endpoint):
    db, provider, _ = endpoint
    main.update_ddns(FakeRequest(body={"household_id": "h1", "subdomain": "myhome", "ipv4": "203.0.113.1"}))
    headers = {"Authorization": f"ApiKey {API_KEY}"}

    _, status, _ = main.update_ddns(FakeRequest(body={"subdomain": "hijack", "ipv4": "203.0.113.9"}, headers=headers))
    assert status == 403

    body, status, _ = main.update_ddns(FakeRequest(body={"ipv4": "203.0.113.9"}, headers=headers))
    assert status == 200
    assert provider.records[("myhome.example.com", "A")] == "203.0.113.9"
    assert db.store["households/h1/ddns/current"]["updated_by"] == ddns.SOURCE_CLIENT


@pytest.mark.usefixtures("endpoint")
def test_client_with_revoked_key_is_rejected():
    _, status, _ = main.update_ddns(FakeRequest(method="GET", headers={"Authorization": "ApiKey hpk_h1_wrong"}))
    assert status == 401


@pytest.mark.usefixtures("endpoint")
def test_get_status_hides_credentials():
    body, status, _ = main.update_ddns(FakeRequest(method="GET", args={"household_id": "h1"}))
    assert status == 200
    assert body["enabled"] is True and body["can_manage"] is True
    assert "t" not in body.values() and not any("token" in key for key in body)


@pytest.mark.usefixtures("endpoint")
def test_provider_error_returns_502_without_leaking_details(monkeypatch):
    monkeypatch.setattr(main.ddns, "build_dns_provider", lambda settings, project: FailingDnsProvider())
    body, status, _ = main.update_ddns(FakeRequest(body={"household_id": "h1", "subdomain": "myhome", "ipv4": "203.0.113.1"}))
    assert (body, status) == ({"error": "DNS provider error"}, 502)


def test_revoking_permission_releases_hostname(endpoint):
    db, provider, call_as = endpoint
    main.update_ddns(FakeRequest(body={"household_id": "h1", "subdomain": "myhome", "ipv4": "203.0.113.1"}))

    call_as("u-admin", "admin@example.com")
    body, status, _ = main.set_household_permissions(FakeRequest(body={"household_id": "h1", "permissions": {"ddns": False}}))

    assert status == 200
    assert body["ddns_cleanup"] == "done"
    assert provider.records == {}
    assert "ddns_subdomains/myhome" not in db.store


def test_rename_failure_keeps_old_record_and_rolls_back_new_reservation(endpoint, monkeypatch):
    db, provider, _ = endpoint
    _, status, _ = main.update_ddns(FakeRequest(body={"household_id": "h1", "subdomain": "oldhome", "ipv4": "203.0.113.1"}))
    assert status == 200

    monkeypatch.setattr(main.ddns, "build_dns_provider", lambda settings, project: FailingDnsProvider())
    body, status, _ = main.update_ddns(FakeRequest(body={"household_id": "h1", "subdomain": "newhome", "ipv4": "203.0.113.2"}))

    assert (body, status) == ({"error": "DNS provider error"}, 502)
    assert provider.records[("oldhome.example.com", "A")] == "203.0.113.1"
    assert "ddns_subdomains/oldhome" in db.store
    assert "ddns_subdomains/newhome" not in db.store
    assert db.store["households/h1/ddns/current"]["subdomain"] == "oldhome"


@pytest.mark.usefixtures("endpoint")
def test_non_object_json_body_does_not_crash():
    body, status, _ = main.update_ddns(FakeRequest(body=["not", "an", "object"]))
    assert status == 403
    assert "error" in body


def test_owner_sets_interval(endpoint):
    db, _, _ = endpoint
    body, status, _ = main.update_ddns(FakeRequest(body={"household_id": "h1", "action": "set_interval", "interval_minutes": 120}))
    assert (body, status) == ({"ok": True, "interval_minutes": 120}, 200)
    assert db.store["households/h1/ddns/current"]["interval_minutes"] == 120


def test_invalid_interval_returns_400(endpoint):
    _, status, _ = main.update_ddns(FakeRequest(body={"household_id": "h1", "action": "set_interval", "interval_minutes": 7}))
    assert status == 400


def test_member_and_client_cannot_set_interval(endpoint):
    _, _, call_as = endpoint
    call_as("u-member", "member@example.com")
    _, status, _ = main.update_ddns(FakeRequest(body={"household_id": "h1", "action": "set_interval", "interval_minutes": 5}))
    assert status == 403

    headers = {"Authorization": f"ApiKey {API_KEY}"}
    _, status, _ = main.update_ddns(FakeRequest(body={"action": "set_interval", "interval_minutes": 5}, headers=headers))
    assert status == 403
