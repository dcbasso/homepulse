"""Dynamic DNS (DDNS) per household (ADR 0012).

Each household granted the `ddns` permission (ADR 0011) may own one hostname
`<subdomain>.<base_domain>` under the platform owner's domain, with an A and/or
AAAA record kept pointing at the household's public IP. The Rust client
reports IP changes with the household's ingest API key; members manage the
hostname from the SPA.

The DNS provider and its credentials are deploy-time settings (environment
variables and Secret Manager, see terraform/function.tf), never Firestore
data, so no household can read or change them. Hostnames are unique across
the platform through server-only reservation documents in
`ddns_subdomains/{subdomain}`.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

import requests
from google.api_core.exceptions import Conflict
from googleapiclient.discovery import build

logger = logging.getLogger(__name__)

COLLECTION_HOUSEHOLDS = "households"
COLLECTION_DDNS = "ddns"
COLLECTION_DDNS_HISTORY = "ddns_history"
COLLECTION_DDNS_SUBDOMAINS = "ddns_subdomains"
DDNS_DOC = "current"

PROVIDER_NONE = "none"
PROVIDER_CLOUDFLARE = "cloudflare"
PROVIDER_GCP = "gcp"
_ACTIVE_PROVIDERS = {PROVIDER_CLOUDFLARE, PROVIDER_GCP}

RECORD_TYPE_IPV4 = "A"
RECORD_TYPE_IPV6 = "AAAA"

# Check intervals a household may choose on the DDNS screen; the deploy-time
# DDNS_INTERVAL_MINUTES (default 30) applies until it picks one.
ALLOWED_INTERVAL_MINUTES: tuple[int, ...] = (5, 10, 15, 20, 25, 30, 40, 50, 60, 90, 120, 180, 240, 300, 360, 420, 480, 540, 600, 660, 720)
DEFAULT_INTERVAL_MINUTES = 30
DEFAULT_TTL = 300
MIN_TTL = 60
MAX_TTL = 86400
HTTP_TIMEOUT_SECONDS = 15

# Cloudflare requires TTL 1 ("automatic") on proxied records.
CLOUDFLARE_AUTOMATIC_TTL = 1
CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4"

STATUS_UPDATED = "updated"
STATUS_UNCHANGED = "unchanged"

SOURCE_WEB = "web"
SOURCE_CLIENT = "client"

# Labels no household may claim, on top of the deploy-time
# DDNS_RESERVED_SUBDOMAINS list. The super-admin is exempt.
DEFAULT_RESERVED_SUBDOMAINS: tuple[str, ...] = (
    "www",
    "mail",
    "api",
    "admin",
    "ns1",
    "ns2",
    "whoami",
    "homepulse",
    "ftp",
    "smtp",
    "imap",
    "pop",
    "vpn",
    "proxy",
    "cdn",
    "status",
    "root",
    "localhost",
)

# RFC 1123 single DNS label: 1..63 lowercase alphanumeric chars, internal hyphens only.
_SUBDOMAIN_REGEX = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class DdnsError(Exception):
    """Base exception for DDNS operations."""


class DdnsValidationError(DdnsError):
    """Raised when input or configuration is invalid (HTTP 400)."""


class DdnsConflictError(DdnsError):
    """Raised when a subdomain is already owned by another household (HTTP 409)."""


class DdnsProviderError(DdnsError):
    """Raised when the upstream DNS provider rejects or fails a request (HTTP 502)."""


@dataclass(frozen=True)
class DdnsSettings:
    """Deploy-time DDNS settings, read from environment variables.

    Attributes:
        provider: "none", "cloudflare" or "gcp".
        base_domain: Apex domain under which household hostnames live.
        ttl: DNS record TTL in seconds, clamped to [MIN_TTL, MAX_TTL].
        interval_minutes: Check interval the client is told to use.
        reserved_subdomains: Labels households may not claim.
        cloudflare_zone_id: Cloudflare zone ID (provider "cloudflare").
        cloudflare_api_token: Cloudflare token with DNS edit rights; never logged or returned.
        cloudflare_proxied: Whether Cloudflare records are proxied.
        gcp_managed_zone: Cloud DNS managed zone name (provider "gcp").
    """

    provider: str = PROVIDER_NONE
    base_domain: str = ""
    ttl: int = DEFAULT_TTL
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES
    reserved_subdomains: tuple[str, ...] = DEFAULT_RESERVED_SUBDOMAINS
    cloudflare_zone_id: str = ""
    cloudflare_api_token: str = ""
    cloudflare_proxied: bool = False
    gcp_managed_zone: str = ""

    @property
    def active(self) -> bool:
        """True when a DNS provider and a base domain are configured."""
        return self.provider in _ACTIVE_PROVIDERS and bool(self.base_domain)


def load_settings(env: Mapping[str, str] | None = None) -> DdnsSettings:
    """Builds DdnsSettings from environment variables, with safe defaults.

    Args:
        env: Variables to read; defaults to `os.environ`.

    Returns:
        The parsed settings.
    """
    env = os.environ if env is None else env
    extra_reserved = [label.strip().lower() for label in env.get("DDNS_RESERVED_SUBDOMAINS", "").split(",")]
    return DdnsSettings(
        provider=env.get("DDNS_PROVIDER", PROVIDER_NONE).strip().lower(),
        base_domain=env.get("DDNS_BASE_DOMAIN", "").strip().lower().strip("."),
        ttl=_clamp_ttl(env.get("DDNS_TTL")),
        interval_minutes=normalize_interval_minutes(env.get("DDNS_INTERVAL_MINUTES")),
        reserved_subdomains=tuple(dict.fromkeys([*DEFAULT_RESERVED_SUBDOMAINS, *filter(None, extra_reserved)])),
        cloudflare_zone_id=env.get("CLOUDFLARE_ZONE_ID", "").strip(),
        cloudflare_api_token=env.get("CLOUDFLARE_API_TOKEN", "").strip(),
        cloudflare_proxied=env.get("CLOUDFLARE_PROXIED", "").strip().lower() == "true",
        gcp_managed_zone=env.get("GCP_DNS_MANAGED_ZONE", "").strip(),
    )


def _clamp_ttl(value: Any) -> int:
    """Parses a TTL and clamps it to [MIN_TTL, MAX_TTL].

    Args:
        value: Raw TTL value (string or number), or None.

    Returns:
        The clamped TTL, or DEFAULT_TTL when the value is missing or invalid.
    """
    try:
        return max(MIN_TTL, min(MAX_TTL, int(value)))
    except (TypeError, ValueError):
        return DEFAULT_TTL


def normalize_interval_minutes(value: Any) -> int:
    """Normalizes a configured interval to one of ALLOWED_INTERVAL_MINUTES.

    Args:
        value: Raw interval value.

    Returns:
        The interval if allowed, else DEFAULT_INTERVAL_MINUTES.
    """
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_MINUTES
    return parsed if parsed in ALLOWED_INTERVAL_MINUTES else DEFAULT_INTERVAL_MINUTES


class DnsProvider(ABC):
    """Abstract interface for authoritative DNS record operations."""

    @abstractmethod
    def get_record(self, fqdn: str, record_type: str) -> str | None:
        """Fetches the current IP value for a DNS record, or None if absent.

        Args:
            fqdn: Fully-qualified domain name (without trailing dot).
            record_type: "A" or "AAAA".

        Returns:
            The IP address currently configured in DNS, or None.
        """

    @abstractmethod
    def upsert_record(self, fqdn: str, record_type: str, value: str, ttl: int) -> None:
        """Creates or updates a DNS record with the given IP address.

        Args:
            fqdn: Fully-qualified domain name (without trailing dot).
            record_type: "A" or "AAAA".
            value: IPv4 or IPv6 address.
            ttl: Time to live in seconds.
        """

    @abstractmethod
    def delete_record(self, fqdn: str, record_type: str) -> None:
        """Deletes a DNS record if it exists.

        Args:
            fqdn: Fully-qualified domain name (without trailing dot).
            record_type: "A" or "AAAA".
        """


class CloudflareDnsProvider(DnsProvider):
    """Cloudflare DNS v4 API provider."""

    def __init__(self, zone_id: str, api_token: str, proxied: bool = False) -> None:
        """Initializes the Cloudflare DNS provider.

        Args:
            zone_id: Cloudflare zone ID.
            api_token: Scoped Cloudflare API token with DNS Edit permission.
            proxied: Whether created/updated records use the Cloudflare proxy.

        Raises:
            DdnsValidationError: If zone_id or api_token is missing.
        """
        if not zone_id or not api_token:
            raise DdnsValidationError("Cloudflare zone_id and api_token must be configured.")
        self._zone_id = zone_id
        self._api_token = api_token
        self._proxied = proxied

    def _headers(self) -> dict[str, str]:
        """Builds the HTTP headers for Cloudflare API requests."""
        return {"Authorization": f"Bearer {self._api_token}", "Content-Type": "application/json"}

    def _records_url(self) -> str:
        """Returns the DNS records endpoint of the configured zone."""
        return f"{CLOUDFLARE_API_BASE}/zones/{self._zone_id}/dns_records"

    def _call(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        """Calls the Cloudflare API and returns its decoded `result`.

        Args:
            method: HTTP method.
            url: Full endpoint URL.
            **kwargs: Extra arguments for `requests.request` (params, json).

        Returns:
            The decoded JSON response body.

        Raises:
            DdnsProviderError: On network errors or an unsuccessful response.
        """
        try:
            resp = requests.request(method, url, headers=self._headers(), timeout=HTTP_TIMEOUT_SECONDS, **kwargs)
            data = resp.json()
        except Exception as exc:
            raise DdnsProviderError(f"Cloudflare request failed: {exc}") from exc
        if not resp.ok or not data.get("success"):
            raise DdnsProviderError(f"Cloudflare error: {data.get('errors') or resp.status_code}")
        return data

    def _find_record(self, fqdn: str, record_type: str) -> dict[str, Any] | None:
        """Looks up an existing record by name and type.

        Args:
            fqdn: Fully-qualified domain name.
            record_type: "A" or "AAAA".

        Returns:
            The first matching Cloudflare record, or None.
        """
        data = self._call("GET", self._records_url(), params={"type": record_type, "name": fqdn})
        results = data.get("result") or []
        return results[0] if results else None

    def get_record(self, fqdn: str, record_type: str) -> str | None:
        """Fetches the current IP value of a Cloudflare record."""
        record = self._find_record(fqdn, record_type)
        return str(record["content"]) if record and "content" in record else None

    def upsert_record(self, fqdn: str, record_type: str, value: str, ttl: int) -> None:
        """Creates or updates a Cloudflare record."""
        existing = self._find_record(fqdn, record_type)
        payload = {
            "type": record_type,
            "name": fqdn,
            "content": value,
            "ttl": CLOUDFLARE_AUTOMATIC_TTL if self._proxied else ttl,
            "proxied": self._proxied,
        }
        if existing:
            self._call("PUT", f"{self._records_url()}/{existing['id']}", json=payload)
        else:
            self._call("POST", self._records_url(), json=payload)

    def delete_record(self, fqdn: str, record_type: str) -> None:
        """Deletes a Cloudflare record if it exists."""
        existing = self._find_record(fqdn, record_type)
        if existing:
            self._call("DELETE", f"{self._records_url()}/{existing['id']}")


class GcpCloudDnsProvider(DnsProvider):
    """Google Cloud DNS API v1 provider using Application Default Credentials."""

    def __init__(self, project_id: str, managed_zone: str) -> None:
        """Initializes the Cloud DNS provider.

        Args:
            project_id: GCP project owning the managed zone.
            managed_zone: Name of the Cloud DNS managed zone.

        Raises:
            DdnsValidationError: If project_id or managed_zone is missing.
        """
        if not project_id or not managed_zone:
            raise DdnsValidationError("GCP project_id and managed_zone must be configured.")
        self._project_id = project_id
        self._managed_zone = managed_zone
        self._service = build("dns", "v1", cache_discovery=False)

    @staticmethod
    def _to_dns_name(fqdn: str) -> str:
        """Adds the trailing dot Cloud DNS requires."""
        return fqdn.rstrip(".") + "."

    def _find_rrset(self, fqdn: str, record_type: str) -> dict[str, Any] | None:
        """Looks up an existing ResourceRecordSet.

        Args:
            fqdn: Fully-qualified domain name.
            record_type: "A" or "AAAA".

        Returns:
            The matching record set, or None.

        Raises:
            DdnsProviderError: If the Cloud DNS API call fails.
        """
        try:
            response = (
                self._service.resourceRecordSets()
                .list(project=self._project_id, managedZone=self._managed_zone,
                      name=self._to_dns_name(fqdn), type=record_type)
                .execute()
            )
        except Exception as exc:
            raise DdnsProviderError(f"Cloud DNS lookup failed: {exc}") from exc
        rrsets = response.get("rrsets") or []
        return rrsets[0] if rrsets else None

    def _apply_change(self, change_body: dict[str, Any]) -> None:
        """Submits a Cloud DNS change.

        Args:
            change_body: Change with `additions` and/or `deletions`.

        Raises:
            DdnsProviderError: If the Cloud DNS API call fails.
        """
        try:
            self._service.changes().create(
                project=self._project_id, managedZone=self._managed_zone, body=change_body
            ).execute()
        except Exception as exc:
            raise DdnsProviderError(f"Cloud DNS write failed: {exc}") from exc

    def get_record(self, fqdn: str, record_type: str) -> str | None:
        """Fetches the current IP value of a Cloud DNS record."""
        rrset = self._find_rrset(fqdn, record_type)
        rrdatas = rrset.get("rrdatas") if rrset else None
        return str(rrdatas[0]) if rrdatas else None

    def upsert_record(self, fqdn: str, record_type: str, value: str, ttl: int) -> None:
        """Creates or replaces a Cloud DNS record set."""
        existing = self._find_rrset(fqdn, record_type)
        change: dict[str, Any] = {
            "additions": [{"name": self._to_dns_name(fqdn), "type": record_type, "ttl": ttl, "rrdatas": [value]}]
        }
        if existing:
            change["deletions"] = [existing]
        self._apply_change(change)

    def delete_record(self, fqdn: str, record_type: str) -> None:
        """Deletes a Cloud DNS record set if it exists."""
        existing = self._find_rrset(fqdn, record_type)
        if existing:
            self._apply_change({"deletions": [existing]})


def build_dns_provider(settings: DdnsSettings, project_id: str) -> DnsProvider:
    """Instantiates the DNS provider selected at deploy time.

    Args:
        settings: Loaded DDNS settings.
        project_id: GCP project ID (used by GcpCloudDnsProvider).

    Returns:
        A concrete DnsProvider.

    Raises:
        DdnsValidationError: If DDNS is not configured or misconfigured.
    """
    if not settings.active:
        raise DdnsValidationError("DDNS is not configured on this platform.")
    if settings.provider == PROVIDER_CLOUDFLARE:
        return CloudflareDnsProvider(
            settings.cloudflare_zone_id, settings.cloudflare_api_token, settings.cloudflare_proxied
        )
    return GcpCloudDnsProvider(project_id, settings.gcp_managed_zone)


def validate_subdomain(subdomain: Any, reserved_subdomains: Iterable[str], exempt_from_reserved: bool) -> str:
    """Validates and normalizes a single-label subdomain.

    Args:
        subdomain: Candidate label (e.g. "myhome").
        reserved_subdomains: Labels households may not claim.
        exempt_from_reserved: Whether the caller may use reserved labels (super-admin).

    Returns:
        The normalized lowercase label.

    Raises:
        DdnsValidationError: If the label is invalid or reserved.
    """
    normalized = str(subdomain or "").strip().lower()
    if not _SUBDOMAIN_REGEX.match(normalized):
        raise DdnsValidationError("Subdomain must be 1-63 lowercase letters, digits, or internal hyphens.")
    if not exempt_from_reserved and normalized in set(reserved_subdomains):
        raise DdnsValidationError(f"Subdomain '{normalized}' is reserved and cannot be used.")
    return normalized


def validate_ip(value: Any, expected_version: int) -> str | None:
    """Validates an optional IP address against the expected version.

    Args:
        value: Candidate IP, or None/empty.
        expected_version: 4 or 6.

    Returns:
        The canonical IP, or None when the input is empty.

    Raises:
        DdnsValidationError: If the value is not a valid IP of that version.
    """
    if value is None or not str(value).strip():
        return None
    cleaned = str(value).strip()
    try:
        parsed = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise DdnsValidationError(f"Invalid IPv{expected_version} address: {cleaned}") from exc
    if parsed.version != expected_version:
        raise DdnsValidationError(f"Expected an IPv{expected_version} address, got IPv{parsed.version}.")
    return str(parsed)


def _record_ref(db: Any, household_id: str) -> Any:
    """Returns the reference to a household's DDNS record document."""
    return db.collection(COLLECTION_HOUSEHOLDS).document(household_id).collection(COLLECTION_DDNS).document(DDNS_DOC)


def _history_collection(db: Any, household_id: str) -> Any:
    """Returns a household's DDNS change history collection."""
    return db.collection(COLLECTION_HOUSEHOLDS).document(household_id).collection(COLLECTION_DDNS_HISTORY)


def _subdomain_ref(db: Any, subdomain: str) -> Any:
    """Returns the platform-wide reservation document of a subdomain."""
    return db.collection(COLLECTION_DDNS_SUBDOMAINS).document(subdomain)


def validate_interval_minutes(value: Any) -> int:
    """Validates a household-chosen check interval.

    Args:
        value: Raw interval from the request.

    Returns:
        The interval, as an int.

    Raises:
        DdnsValidationError: If the value is not one of ALLOWED_INTERVAL_MINUTES.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value not in ALLOWED_INTERVAL_MINUTES:
        raise DdnsValidationError(f"Interval must be one of {list(ALLOWED_INTERVAL_MINUTES)} minutes.")
    return value


def _effective_interval_minutes(record: Mapping[str, Any], settings: DdnsSettings) -> int:
    """Returns the household's chosen interval, or the deploy-time default.

    Args:
        record: The household's DDNS record (may be empty).
        settings: Loaded DDNS settings.

    Returns:
        The interval the client should use, in minutes.
    """
    chosen = record.get("interval_minutes")
    return chosen if chosen in ALLOWED_INTERVAL_MINUTES else settings.interval_minutes


def set_interval_minutes(db: Any, household_id: str, interval_minutes: Any) -> int:
    """Stores the household's DDNS check interval.

    Kept in the household's DDNS record, so releasing the hostname (or
    revoking the `ddns` permission) resets it to the default.

    Args:
        db: Firestore client.
        household_id: Household to update.
        interval_minutes: Raw interval from the request.

    Returns:
        The stored interval.

    Raises:
        DdnsValidationError: If the interval is not allowed.
    """
    interval = validate_interval_minutes(interval_minutes)
    _record_ref(db, household_id).set({"interval_minutes": interval}, merge=True)
    logger.info("DDNS interval for household %s set to %d minutes", household_id, interval)
    return interval


def get_status(db: Any, household_id: str, settings: DdnsSettings) -> dict[str, Any]:
    """Builds the non-sensitive DDNS status of a household.

    Never includes provider credentials. Also serves as the client's remote
    configuration (`enabled`, `interval_minutes`, known IPs).

    Args:
        db: Firestore client.
        household_id: Household to describe.
        settings: Loaded DDNS settings.

    Returns:
        JSON-serializable status.
    """
    snapshot = _record_ref(db, household_id).get()
    record = (snapshot.to_dict() or {}) if snapshot.exists else {}
    return {
        "enabled": settings.active,
        "base_domain": settings.base_domain,
        "interval_minutes": _effective_interval_minutes(record, settings),
        "allowed_interval_minutes": list(ALLOWED_INTERVAL_MINUTES),
        "subdomain": record.get("subdomain", ""),
        "fqdn": record.get("fqdn", ""),
        "ipv4": record.get("ipv4"),
        "ipv6": record.get("ipv6"),
        "last_status": record.get("last_status", ""),
    }


def _claim_subdomain(db: Any, subdomain: str, household_id: str) -> None:
    """Reserves a subdomain for a household, platform-wide.

    Uses `create()`, which fails atomically if the reservation already
    exists, so two households cannot claim the same label concurrently.

    Args:
        db: Firestore client.
        subdomain: Normalized label.
        household_id: Household claiming it.

    Raises:
        DdnsConflictError: If another household already owns the label.
    """
    ref = _subdomain_ref(db, subdomain)
    try:
        ref.create({"household_id": household_id, "created_at": datetime.now(timezone.utc)})
    except Conflict:
        owner = (ref.get().to_dict() or {}).get("household_id")
        if owner != household_id:
            raise DdnsConflictError(f"Subdomain '{subdomain}' is already in use.") from None


def _sync_record_type(provider: DnsProvider, fqdn: str, record_type: str, desired_ip: str | None, ttl: int) -> bool:
    """Updates one record type only when its value differs.

    Args:
        provider: DNS provider.
        fqdn: Target hostname.
        record_type: "A" or "AAAA".
        desired_ip: Desired value, or None to leave this family untouched.
        ttl: TTL in seconds.

    Returns:
        True if a DNS write was performed.
    """
    if not desired_ip or provider.get_record(fqdn, record_type) == desired_ip:
        return False
    provider.upsert_record(fqdn, record_type, desired_ip, ttl)
    return True


def _delete_hostname(provider: DnsProvider | None, fqdn: str) -> None:
    """Deletes a hostname's A and AAAA records, if a provider is available.

    Args:
        provider: DNS provider, or None to skip DNS changes.
        fqdn: Hostname to delete.
    """
    if provider is not None and fqdn:
        provider.delete_record(fqdn, RECORD_TYPE_IPV4)
        provider.delete_record(fqdn, RECORD_TYPE_IPV6)


def sync_household_record(
    db: Any,
    provider: DnsProvider,
    settings: DdnsSettings,
    household_id: str,
    subdomain: str | None,
    ipv4: Any,
    ipv6: Any,
    source: str,
    exempt_from_reserved: bool = False,
) -> dict[str, Any]:
    """Validates input and idempotently syncs a household's A/AAAA records.

    Args:
        db: Firestore client.
        provider: DNS provider.
        settings: Loaded DDNS settings.
        household_id: Household that owns the hostname.
        subdomain: New label, or None to keep the current one.
        ipv4: Desired IPv4 (optional; the last known one is kept when absent).
        ipv6: Desired IPv6 (optional; the last known one is kept when absent).
        source: SOURCE_WEB or SOURCE_CLIENT, recorded in the history.
        exempt_from_reserved: Whether reserved labels may be used (super-admin).

    Returns:
        JSON-serializable result, including the client's remote configuration.

    Raises:
        DdnsValidationError: If configuration or input is invalid.
        DdnsConflictError: If the label belongs to another household.
        DdnsProviderError: If the DNS provider fails.
    """
    valid_v4 = validate_ip(ipv4, 4)
    valid_v6 = validate_ip(ipv6, 6)

    record_ref = _record_ref(db, household_id)
    snapshot = record_ref.get()
    existing = (snapshot.to_dict() or {}) if snapshot.exists else {}
    old_subdomain = existing.get("subdomain", "")
    old_fqdn = existing.get("fqdn", "")

    requested = subdomain if subdomain is not None and str(subdomain).strip() else old_subdomain
    if not requested:
        raise DdnsValidationError("Choose a hostname before updating IP addresses.")
    target_subdomain = validate_subdomain(requested, settings.reserved_subdomains, exempt_from_reserved)
    target_fqdn = f"{target_subdomain}.{settings.base_domain}"

    effective_v4 = valid_v4 or existing.get("ipv4")
    effective_v6 = valid_v6 or existing.get("ipv6")
    if not effective_v4 and not effective_v6:
        raise DdnsValidationError("At least one valid IPv4 or IPv6 address is required.")

    renamed = bool(old_subdomain) and old_subdomain != target_subdomain
    claimed = False
    if target_subdomain != old_subdomain:
        _claim_subdomain(db, target_subdomain, household_id)
        claimed = True

    try:
        updated_v4 = _sync_record_type(provider, target_fqdn, RECORD_TYPE_IPV4, effective_v4, settings.ttl)
        updated_v6 = _sync_record_type(provider, target_fqdn, RECORD_TYPE_IPV6, effective_v6, settings.ttl)
    except DdnsProviderError:
        if claimed:
            _subdomain_ref(db, target_subdomain).delete()
        raise

    if renamed:
        _delete_hostname(provider, old_fqdn)
        _subdomain_ref(db, old_subdomain).delete()

    changed = renamed or updated_v4 or updated_v6 or not snapshot.exists
    status = STATUS_UPDATED if changed else STATUS_UNCHANGED
    now = datetime.now(timezone.utc)

    record: dict[str, Any] = {
        "subdomain": target_subdomain,
        "fqdn": target_fqdn,
        "ipv4": effective_v4,
        "ipv6": effective_v6,
        "last_status": status,
        "last_checked_at": now,
        "updated_by": source,
    }
    if changed:
        record["last_updated_at"] = now
        _history_collection(db, household_id).add({
            "fqdn": target_fqdn,
            "previous_fqdn": old_fqdn or None,
            "previous_ipv4": existing.get("ipv4"),
            "new_ipv4": effective_v4,
            "previous_ipv6": existing.get("ipv6"),
            "new_ipv6": effective_v6,
            "source": source,
            "timestamp": now,
        })
    record_ref.set(record, merge=True)

    logger.info("DDNS sync for household %s (%s): %s via %s", household_id, target_fqdn, status, source)
    return {
        "ok": True,
        "status": status,
        "enabled": settings.active,
        "interval_minutes": _effective_interval_minutes(existing, settings),
        "subdomain": target_subdomain,
        "fqdn": target_fqdn,
        "ipv4": effective_v4,
        "ipv6": effective_v6,
    }


def release_household_ddns(db: Any, provider: DnsProvider | None, household_id: str) -> dict[str, Any]:
    """Removes a household's hostname: DNS records, reservation, record and history.

    Used when the owner gives up the hostname and when the super-admin
    revokes the `ddns` permission, so no hostname keeps pointing at an IP the
    household may no longer hold.

    Args:
        db: Firestore client.
        provider: DNS provider, or None to skip DNS changes (DDNS not configured).
        household_id: Household to clean up.

    Returns:
        Summary with the deleted hostname and number of history entries removed.

    Raises:
        DdnsProviderError: If the DNS provider fails (Firestore is left untouched).
    """
    record_ref = _record_ref(db, household_id)
    snapshot = record_ref.get()
    record = (snapshot.to_dict() or {}) if snapshot.exists else {}
    fqdn = record.get("fqdn", "")
    _delete_hostname(provider, fqdn)

    if record.get("subdomain"):
        reservation = _subdomain_ref(db, record["subdomain"])
        if (reservation.get().to_dict() or {}).get("household_id") == household_id:
            reservation.delete()
    if snapshot.exists:
        record_ref.delete()

    history_deleted = 0
    for entry in _history_collection(db, household_id).stream():
        entry.reference.delete()
        history_deleted += 1

    logger.info("DDNS released for household %s (fqdn=%s, history=%d)", household_id, fqdn or "none", history_deleted)
    return {"ok": True, "deleted_fqdn": fqdn, "history_deleted": history_deleted}
