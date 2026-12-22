"""Cloud Function — Internet Monitor.

Triggered by Cloud Scheduler every minute. Reads the latest heartbeat
document from Firestore, compares its timestamp against a configurable
threshold, and sends Gmail alerts on state transitions (up→down, down→up).
Incident records are persisted in Firestore.
"""

import base64
import email.mime.image
import email.mime.multipart
import email.mime.text
import logging
import os
import sys
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import functions_framework
import requests
from google.cloud import firestore
from google.oauth2 import id_token as google_id_token
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

import api_keys
import ddns
from email_template import build_html_email
from ingest import _extract_api_key, _resolve_household_id
from ingest import ingest_heartbeat, ingest_speedtest  # noqa: F401 -- re-exported as Cloud Function entry points

# The Cloud Run Python runtime pre-configures the root logger with its own
# handler, making `logging.basicConfig()` a no-op (it only takes effect when
# the root logger has no handlers yet). Attaching an explicit handler here
# guarantees INFO-level logs are emitted regardless of that pre-existing setup.
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
logger.propagate = False
_handler = logging.StreamHandler(sys.stdout)
_handler.setLevel(logging.INFO)
logger.addHandler(_handler)

COLLECTION_HOUSEHOLDS = "households"
COLLECTION_HEARTBEAT = "heartbeats"
COLLECTION_STATE = "monitor_state"
COLLECTION_CONFIG = "monitor_config"
COLLECTION_INCIDENTS = "incidents"

# Value of `households/{id}.status` that marks a household as eligible for
# the periodic outage check. Mirrors ingest.py's HOUSEHOLD_STATUS_ACTIVE.
HOUSEHOLD_STATUS_ACTIVE = "active"

# Value of `households/{id}.status` that marks a household as deactivated by
# the platform admin — excluded from the outage check (see
# _list_active_households) and rejected by ingest.py, without deleting
# any of its data.
HOUSEHOLD_STATUS_INACTIVE = "inactive"

# Every value `set_household_status` accepts for `households/{id}.status`.
_VALID_HOUSEHOLD_STATUSES = {HOUSEHOLD_STATUS_ACTIVE, HOUSEHOLD_STATUS_INACTIVE}

# Number of consecutive checks that must see a stale heartbeat before an
# outage is confirmed and an alert is sent. Debounces single-sample false
# positives (e.g. a transient Firestore read anomaly) without meaningfully
# delaying detection of a real outage (adds at most one scheduler interval).
DOWN_CONFIRMATION_CHECKS = 2
STATE_DOC = "current"
CONFIG_DOC = "current"

DEFAULT_MAX_MINUTES = 5
DEFAULT_SUBJECT_DOWN = "[homepulse] Internet is down"
DEFAULT_SUBJECT_UP = "[homepulse] Internet is back"
DEFAULT_BODY_DOWN = (
    "No heartbeat received since ${DATETIME_DOWN}.\n\n"
    "Hi ${NAME}, you will receive another email once the internet comes back."
)
DEFAULT_BODY_UP = (
    "Hi ${NAME}, the internet is back!\n\n"
    "Down at: ${DATETIME_DOWN}\nRecovered at: ${DATETIME_UP}\nTotal downtime: ${TOTAL_TIME} min"
)

# Fallback timezone/format applied when `monitor_config/current` has no
# `timezone`/`date_format` field yet, or holds a value that fails to parse.
DEFAULT_TIMEZONE = "UTC"
DEFAULT_DATE_FORMAT = "%d/%m/%Y %H:%M:%S %Z"

TELEGRAM_API_BASE = "https://api.telegram.org"

# Telegram rejects sendPhoto calls whose `caption` exceeds this length.
TELEGRAM_CAPTION_MAX_LENGTH = 1024

# Logo bundled with the Cloud Function source (see terraform/function.tf,
# which zips this whole directory), used both as the Telegram photo and as
# the embedded header image in HTML emails.
LOGO_PATH = os.path.join(os.path.dirname(__file__), "assets", "logo.png")

# Marker prepended to the subject/caption of a send_test_alert message so
# recipients can immediately tell it's a drill, not a real outage.
TEST_ALERT_PREFIX = "[TESTE] "

# Synthetic outage duration used to fill ${TOTAL_TIME} in a send_test_alert
# preview — there is no real incident behind a test send.
TEST_ALERT_DOWNTIME_MINUTES = 8

# CORS headers for send_test_alert, the only Cloud Function in this project
# called directly from the browser (the others are invoked by Cloud Scheduler
# or the Rust client, which aren't subject to CORS). Open to any origin since
# the endpoint is protected by its own Firebase ID token + email check below,
# not by origin — a page on another origin still can't forge a valid token.
_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type",
}

# Roles allowed to manage a household (invite members, issue API keys) —
# mirrors the frontend's `canManage` check (see ADR 0003 for the role model).
_MANAGE_ROLES = {"owner", "admin"}

# Role of the member who owns a household — the default email-alert
# recipient when the household has not configured any (see
# `_load_monitor_config`).
ROLE_OWNER = "owner"

# Keys of the `households/{id}.permissions` map, granted per household by the
# platform super-admin (see `set_household_permissions`). Every permission
# defaults to off: a household without the key does not have it.
#
# PERMISSION_EMAIL_ALERTS gates every email this household can trigger
# (outage/recovery alerts and test sends), since all of them go out through
# the platform owner's Gmail account. Telegram uses each household's own bot
# token and is never gated.
PERMISSION_EMAIL_ALERTS = "email_alerts"

# PERMISSION_DDNS lets a household own a hostname under the platform owner's
# domain, kept pointing at its public IP (see `update_ddns`, ADR 0012).
PERMISSION_DDNS = "ddns"

# Every permission `set_household_permissions` accepts.
_VALID_PERMISSIONS = {PERMISSION_EMAIL_ALERTS, PERMISSION_DDNS}

# Email of the single platform-wide super-admin, allowed to list every
# household (see `list_households`). Not a household role — this is
# authorization for the platform owner across tenants, separate from
# per-household owner/admin/member roles.
SUPER_ADMIN_EMAIL = os.environ.get("SUPER_ADMIN_EMAIL", "")

APP_BASE_URL = "https://homepulse.dantebasso.com.br"
CLIENT_DOWNLOAD_URL = f"{APP_BASE_URL}/client"

INVITE_EMAIL_SUBJECT = "Você foi convidado para o HomePulse"
INVITE_EMAIL_BODY = (
    "Olá!\n\n"
    "Você foi convidado para acompanhar o monitoramento de internet da sua "
    "residência no HomePulse.\n\n"
    f"Acesse: {APP_BASE_URL}\n\n"
    "Se você usa um dispositivo próprio (Raspberry Pi, mini PC, VM) para "
    "coletar os dados de conexão, veja como instalar o cliente aqui: "
    f"{CLIENT_DOWNLOAD_URL}\n\n"
    "Qualquer dúvida, fale com quem te convidou."
)

_gmail_service = None


@dataclass
class MonitorConfig:
    """Monitoring configuration loaded from Firestore.

    Attributes:
        max_minutes: Minutes without heartbeat data before an outage is declared.
        recipients: List of dicts with 'email' and 'name' keys for alert recipients.
        subject_down: Email subject used when the internet goes down.
        subject_up: Email subject used when the internet recovers.
        body_down: Body template for the outage alert. Supports ${NAME} and ${DATETIME_DOWN}.
        body_up: Body template for the recovery alert. Supports ${NAME}, ${DATETIME_DOWN},
            ${DATETIME_UP}, and ${TOTAL_TIME}.
        notify_on_down: Whether to send email alerts when an outage is detected.
        notify_on_recovery: Whether to send email alerts when the internet recovers.
        telegram_recipients: List of dicts with 'name', 'bot_token', and 'chat_id' keys
            for Telegram alert recipients.
        notify_telegram_on_down: Whether to send Telegram alerts when an outage is detected.
        notify_telegram_on_recovery: Whether to send Telegram alerts when the internet recovers.
        timezone: IANA timezone name (e.g. "America/Sao_Paulo") used to render
            ${DATETIME_DOWN}/${DATETIME_UP} placeholders.
        date_format: strftime pattern used to render ${DATETIME_DOWN}/${DATETIME_UP}
            placeholders.
    """

    max_minutes: int
    recipients: list[dict]
    subject_down: str
    subject_up: str
    body_down: str
    body_up: str
    notify_on_down: bool
    notify_on_recovery: bool
    telegram_recipients: list[dict]
    notify_telegram_on_down: bool
    notify_telegram_on_recovery: bool
    timezone: str
    date_format: str


def _get_firestore_client() -> firestore.Client:
    """Returns a Firestore client using the default application credentials.

    Reads GCP_PROJECT_ID and FIRESTORE_DATABASE from environment variables.
    FIRESTORE_DATABASE defaults to "(default)" if not set.

    Returns:
        An authenticated Firestore client for the configured GCP project.
    """
    project_id = os.environ["GCP_PROJECT_ID"]
    database = os.environ.get("FIRESTORE_DATABASE", "(default)")
    return firestore.Client(project=project_id, database=database)


def _household_ref(db: firestore.Client, household_id: str) -> firestore.DocumentReference:
    """Returns the document reference for a household's root document.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household.

    Returns:
        Reference to `households/{household_id}`, the parent of every
        household-scoped subcollection (heartbeats, monitor_state, etc.).
    """
    return db.collection(COLLECTION_HOUSEHOLDS).document(household_id)


def _list_active_households(db: firestore.Client) -> list[tuple[str, dict]]:
    """Lists every household eligible for the outage check, with its root document.

    Returning the document data alongside the ID lets the check read each
    household's `permissions` without an extra Firestore read per household.

    Args:
        db: Authenticated Firestore client.

    Returns:
        (household_id, household_data) pairs for households whose `status`
        field equals HOUSEHOLD_STATUS_ACTIVE.
    """
    docs = db.collection(COLLECTION_HOUSEHOLDS).where("status", "==", HOUSEHOLD_STATUS_ACTIVE).stream()
    return [(doc.id, doc.to_dict() or {}) for doc in docs]


def _has_permission(household_data: dict, permission: str) -> bool:
    """Checks whether a household has been granted a permission by the super-admin.

    Args:
        household_data: The household's root document data.
        permission: One of the PERMISSION_* keys.

    Returns:
        True only when `permissions.<permission>` is exactly True; a missing
        map, missing key, or non-boolean value all mean "not granted".
    """
    permissions = household_data.get("permissions")
    return isinstance(permissions, dict) and permissions.get(permission) is True


def _find_owner_email(db: firestore.Client, household_id: str) -> str | None:
    """Finds the email of a household's owner.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household.

    Returns:
        The owner's email, or None when the household has no owner member
        with an email (not expected in normal operation).
    """
    owners = _household_ref(db, household_id).collection("members").where("role", "==", ROLE_OWNER).limit(1)
    for snap in owners.stream():
        email = (snap.to_dict() or {}).get("email")
        if email:
            return email
    return None


def _load_monitor_config(db: firestore.Client, household_id: str, email_alerts_allowed: bool) -> MonitorConfig:
    """Loads a household's monitoring configuration and applies its email permission.

    Without the email-alerts permission every email recipient is dropped, so
    no outage/recovery email can go out through the platform's Gmail account
    for that household; Telegram recipients are kept. With the permission, a
    household that has not configured any recipient falls back to its own
    owner's email — never to the platform owner's.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household to load configuration for.
        email_alerts_allowed: Whether the household holds PERMISSION_EMAIL_ALERTS.

    Returns:
        The effective MonitorConfig for the outage check.
    """
    config = _read_monitor_config(db, household_id)
    if not email_alerts_allowed:
        if config.recipients:
            logger.info("Household %s: email alerts not permitted — skipping email recipients", household_id)
        return replace(config, recipients=[])
    if config.recipients:
        return config
    owner_email = _find_owner_email(db, household_id)
    return replace(config, recipients=[{"email": owner_email, "name": ""}] if owner_email else [])


def _read_monitor_config(db: firestore.Client, household_id: str) -> MonitorConfig:
    """Reads a household's monitoring configuration from Firestore, falling back to defaults.

    Applies lazy migration: if `alert_emails` is absent, falls back to the
    legacy single `alert_email` field. Recipients may come back empty; see
    `_load_monitor_config` for how that is resolved.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household to load configuration for.

    Returns:
        A MonitorConfig populated from Firestore or defaults.
    """
    doc = _household_ref(db, household_id).collection(COLLECTION_CONFIG).document(CONFIG_DOC).get()
    if doc.exists:
        data = doc.to_dict()
        max_minutes = int(data.get("max_minutes_without_data", DEFAULT_MAX_MINUTES))

        alert_emails = data.get("alert_emails") or []
        if not alert_emails:
            legacy = data.get("alert_email")
            alert_emails = [legacy] if legacy else []

        recipient_names = data.get("recipient_names") or {}
        recipients = [
            {"email": e, "name": recipient_names.get(e, "")}
            for e in alert_emails
        ]

        telegram_recipients = [
            {
                "name": r.get("name", ""),
                "bot_token": r.get("bot_token", ""),
                "chat_id": r.get("chat_id", ""),
            }
            for r in (data.get("telegram_recipients") or [])
        ]

        return MonitorConfig(
            max_minutes=max_minutes,
            recipients=recipients,
            subject_down=data.get("email_subject_down") or DEFAULT_SUBJECT_DOWN,
            subject_up=data.get("email_subject_up") or DEFAULT_SUBJECT_UP,
            body_down=data.get("email_body_down") or DEFAULT_BODY_DOWN,
            body_up=data.get("email_body_up") or DEFAULT_BODY_UP,
            notify_on_down=bool(data.get("notify_on_down", True)),
            notify_on_recovery=bool(data.get("notify_on_recovery", True)),
            telegram_recipients=telegram_recipients,
            notify_telegram_on_down=bool(data.get("notify_telegram_on_down", True)),
            notify_telegram_on_recovery=bool(data.get("notify_telegram_on_recovery", True)),
            timezone=data.get("timezone") or DEFAULT_TIMEZONE,
            date_format=data.get("date_format") or DEFAULT_DATE_FORMAT,
        )

    logger.warning("households/%s/monitor_config/current not found — using defaults", household_id)
    max_minutes = int(os.environ.get("MAX_MINUTES_WITHOUT_DATA", DEFAULT_MAX_MINUTES))
    return MonitorConfig(
        max_minutes=max_minutes,
        recipients=[],
        subject_down=DEFAULT_SUBJECT_DOWN,
        subject_up=DEFAULT_SUBJECT_UP,
        body_down=DEFAULT_BODY_DOWN,
        body_up=DEFAULT_BODY_UP,
        notify_on_down=True,
        notify_on_recovery=True,
        telegram_recipients=[],
        notify_telegram_on_down=True,
        notify_telegram_on_recovery=True,
        timezone=DEFAULT_TIMEZONE,
        date_format=DEFAULT_DATE_FORMAT,
    )


def _resolve_template(template: str, replacements: dict[str, str]) -> str:
    """Substitutes ${KEY} placeholders in a template string.

    Args:
        template: Template string containing ${KEY} placeholders.
        replacements: Map of placeholder key to its replacement value.

    Returns:
        The template with all known placeholders substituted.
    """
    result = template
    for key, value in replacements.items():
        result = result.replace(f"${{{key}}}", value)
    return result


def _format_datetime(dt: datetime, tz_name: str, date_format: str) -> str:
    """Converts a UTC datetime to the given timezone and renders it with a strftime pattern.

    Falls back to DEFAULT_TIMEZONE/DEFAULT_DATE_FORMAT if `tz_name` is not a
    recognized IANA timezone or `date_format` is not a valid strftime pattern,
    since both come from user-editable Firestore config and must not crash
    the alert pipeline.

    Args:
        dt: Timezone-aware UTC datetime to render.
        tz_name: IANA timezone name (e.g. "America/Sao_Paulo").
        date_format: strftime pattern.

    Returns:
        The formatted datetime string.
    """
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    try:
        return dt.astimezone(tz).strftime(date_format)
    except (ValueError, TypeError):
        return dt.astimezone(tz).strftime(DEFAULT_DATE_FORMAT)


def _get_latest_heartbeat_timestamp(db: firestore.Client, household_id: str) -> datetime | None:
    """Queries a household's most recent heartbeat document from Firestore.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household to query.

    Returns:
        The UTC timestamp of the latest document, or None if the collection is empty.
    """
    docs = (
        _household_ref(db, household_id)
        .collection(COLLECTION_HEARTBEAT)
        .order_by("timestamp", direction=firestore.Query.DESCENDING)
        .limit(1)
        .stream()
    )
    for doc in docs:
        data = doc.to_dict()
        ts = data.get("timestamp")
        if isinstance(ts, datetime):
            return ts.astimezone(timezone.utc)
        if isinstance(ts, str):
            return datetime.fromisoformat(ts).astimezone(timezone.utc)
    return None


def _read_monitor_state(db: firestore.Client, household_id: str) -> tuple[bool, int]:
    """Reads a household's current internet-down state from Firestore.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household to read state for.

    Returns:
        A tuple of (internet_down, consecutive_down_checks). internet_down is
        True if the internet was previously flagged as down (and an alert
        already sent). consecutive_down_checks counts how many checks in a
        row have seen a stale heartbeat without yet reaching
        DOWN_CONFIRMATION_CHECKS (used to debounce single-sample anomalies).
    """
    doc = _household_ref(db, household_id).collection(COLLECTION_STATE).document(STATE_DOC).get()
    if doc.exists:
        data = doc.to_dict()
        return (
            bool(data.get("internet_down", False)),
            int(data.get("consecutive_down_checks", 0)),
        )
    return False, 0


def _write_monitor_state(
    db: firestore.Client, household_id: str, internet_down: bool, consecutive_down_checks: int = 0
) -> None:
    """Persists a confirmed internet-down/up state transition to Firestore.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household to write state for.
        internet_down: True if the internet is now considered down.
        consecutive_down_checks: Value to store for the running debounce counter
            (0 on recovery, since the counter restarts from scratch afterwards).
    """
    now = datetime.now(timezone.utc)
    field_name = "last_down_alert_at" if internet_down else "last_recovery_alert_at"
    _household_ref(db, household_id).collection(COLLECTION_STATE).document(STATE_DOC).set(
        {
            "internet_down": internet_down,
            "consecutive_down_checks": consecutive_down_checks,
            field_name: now,
        },
        merge=True,
    )


def _write_down_check_counter(db: firestore.Client, household_id: str, consecutive_down_checks: int) -> None:
    """Persists the running count of consecutive stale-heartbeat checks.

    Used while a potential outage has not yet been confirmed (has not reached
    DOWN_CONFIRMATION_CHECKS), so no alert-related fields are touched.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household to write the counter for.
        consecutive_down_checks: The updated counter value.
    """
    _household_ref(db, household_id).collection(COLLECTION_STATE).document(STATE_DOC).set(
        {"consecutive_down_checks": consecutive_down_checks},
        merge=True,
    )


def _create_incident(db: firestore.Client, household_id: str) -> str:
    """Creates a new incident document marking the start of an outage.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household the incident belongs to.

    Returns:
        The auto-generated document ID of the created incident.
    """
    now = datetime.now(timezone.utc)
    _, ref = _household_ref(db, household_id).collection(COLLECTION_INCIDENTS).add(
        {"started_at": now, "recovered_at": None, "duration_minutes": None}
    )
    return ref.id


def _close_latest_incident(db: firestore.Client, household_id: str) -> tuple[datetime | None, int | None]:
    """Updates a household's most recent open incident with its recovery time and duration.

    Queries the most recent incident by started_at and closes it if still open.
    Avoids a composite index by filtering recovered_at in Python.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household the incident belongs to.

    Returns:
        A tuple of (started_at_utc, duration_minutes). Both are None if no open incident
        was found or the started_at field was missing.
    """
    docs = (
        _household_ref(db, household_id)
        .collection(COLLECTION_INCIDENTS)
        .order_by("started_at", direction=firestore.Query.DESCENDING)
        .limit(1)
        .stream()
    )
    now = datetime.now(timezone.utc)
    for doc in docs:
        data = doc.to_dict()
        if data.get("recovered_at") is not None:
            logger.warning("Latest incident %s is already closed — skipping", doc.id)
            return None, None
        started_at = data.get("started_at")
        started_at_utc = None
        duration = None
        if isinstance(started_at, datetime):
            started_at_utc = started_at.astimezone(timezone.utc)
            duration = round((now - started_at_utc).total_seconds() / 60)
        doc.reference.update({"recovered_at": now, "duration_minutes": duration})
        logger.warning("Incident %s closed — duration: %s min", doc.id, duration)
        return started_at_utc, duration
    return None, None


def _build_gmail_service():
    """Builds an authenticated Gmail API service using OAuth2 secrets from env vars.

    Reads GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET, and GMAIL_REFRESH_TOKEN from
    environment variables (injected from Secret Manager by Cloud Functions).

    Returns:
        An authorized Gmail API Resource object.
    """
    global _gmail_service
    if _gmail_service is not None:
        return _gmail_service

    creds = Credentials(
        token=None,
        refresh_token=os.environ["GMAIL_REFRESH_TOKEN"],
        client_id=os.environ["GMAIL_CLIENT_ID"],
        client_secret=os.environ["GMAIL_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
        scopes=["https://www.googleapis.com/auth/gmail.send"],
    )
    creds.refresh(Request())
    _gmail_service = build("gmail", "v1", credentials=creds)
    return _gmail_service


def _send_email(to: str, subject: str, body: str) -> None:
    """Sends a branded HTML email via the Gmail API, with a plain-text fallback.

    The message is a multipart/related > multipart/alternative structure: a
    plain-text part identical to `body` (for clients that can't render HTML),
    an HTML part wrapping `body` in the HomePulse branded template, and the
    HomePulse logo attached inline and referenced via its Content-ID so it
    renders without depending on external image hosting.

    Args:
        to: Recipient email address.
        subject: Email subject line.
        body: Plain-text email body.
    """
    global _gmail_service
    logo_cid = "homepulse-logo"

    alternative = email.mime.multipart.MIMEMultipart("alternative")
    alternative.attach(email.mime.text.MIMEText(body, "plain"))
    alternative.attach(email.mime.text.MIMEText(build_html_email(body, logo_cid), "html"))

    message = email.mime.multipart.MIMEMultipart("related")
    message["to"] = to
    message["subject"] = subject
    message.attach(alternative)

    with open(LOGO_PATH, "rb") as f:
        logo = email.mime.image.MIMEImage(f.read())
    logo.add_header("Content-ID", f"<{logo_cid}>")
    logo.add_header("Content-Disposition", "inline", filename="logo.png")
    message.attach(logo)

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    try:
        service = _build_gmail_service()
        service.users().messages().send(userId="me", body={"raw": raw}).execute()
    except Exception:
        # Connection may be stale — discard cached service and retry once with a fresh one.
        _gmail_service = None
        service = _build_gmail_service()
        service.users().messages().send(userId="me", body={"raw": raw}).execute()
    logger.info("Email sent to %s — subject: %s", to, subject)


def _send_down_alert(
    recipient: dict,
    last_timestamp: datetime,
    diff_minutes: float,
    subject: str,
    body_template: str,
    tz_name: str,
    date_format: str,
) -> None:
    """Sends an internet-down alert email to a single recipient.

    Resolves ${NAME} and ${DATETIME_DOWN} placeholders in the body template.

    Args:
        recipient: Dict with 'email' and 'name' keys.
        last_timestamp: UTC timestamp of the last received heartbeat record.
        diff_minutes: Minutes elapsed since the last record.
        subject: Email subject line.
        body_template: Body template string with optional placeholders.
        tz_name: IANA timezone name used to render the placeholders.
        date_format: strftime pattern used to render the placeholders.
    """
    body = _resolve_template(body_template, {
        "NAME": recipient["name"],
        "DATETIME_DOWN": _format_datetime(last_timestamp, tz_name, date_format),
    })
    _send_email(to=recipient["email"], subject=subject, body=body)


def _send_recovery_alert(
    recipient: dict,
    recovery_timestamp: datetime,
    started_at: datetime | None,
    duration_minutes: int | None,
    subject: str,
    body_template: str,
    tz_name: str,
    date_format: str,
) -> None:
    """Sends an internet-recovery alert email to a single recipient.

    Resolves ${NAME}, ${DATETIME_DOWN}, ${DATETIME_UP}, and ${TOTAL_TIME}
    placeholders in the body template.

    Args:
        recipient: Dict with 'email' and 'name' keys.
        recovery_timestamp: UTC timestamp when the internet was detected as recovered.
        started_at: UTC timestamp when the outage started, or None if unavailable.
        duration_minutes: Total outage duration in minutes, or None if unavailable.
        subject: Email subject line.
        body_template: Body template string with optional placeholders.
        tz_name: IANA timezone name used to render the placeholders.
        date_format: strftime pattern used to render the placeholders.
    """
    datetime_down = (
        _format_datetime(started_at, tz_name, date_format) if started_at else "unknown"
    )
    total_time = str(duration_minutes) if duration_minutes is not None else "unknown"
    body = _resolve_template(body_template, {
        "NAME": recipient["name"],
        "DATETIME_DOWN": datetime_down,
        "DATETIME_UP": _format_datetime(recovery_timestamp, tz_name, date_format),
        "TOTAL_TIME": total_time,
    })
    _send_email(to=recipient["email"], subject=subject, body=body)


def _send_telegram_message(bot_token: str, chat_id: str, caption: str) -> None:
    """Sends the HomePulse logo with a text caption via the Telegram Bot API.

    Uses sendPhoto instead of sendMessage so every alert carries the HomePulse
    logo. Telegram caps photo captions at TELEGRAM_CAPTION_MAX_LENGTH characters,
    so an overly long caption (e.g. from a user-customized template) is truncated
    rather than rejected by the API.

    Args:
        bot_token: Telegram bot token obtained from @BotFather.
        chat_id: Telegram chat ID (or @channelusername) to send the message to.
        caption: Text shown under the logo (Telegram's sendPhoto has no subject field).
    """
    if len(caption) > TELEGRAM_CAPTION_MAX_LENGTH:
        caption = caption[: TELEGRAM_CAPTION_MAX_LENGTH - 1] + "…"
    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/sendPhoto"
    with open(LOGO_PATH, "rb") as f:
        response = requests.post(
            url,
            data={"chat_id": chat_id, "caption": caption},
            files={"photo": f},
            timeout=10,
        )
    response.raise_for_status()
    logger.info("Telegram photo sent to chat_id %s", chat_id)


def _send_telegram_down_alert(
    recipient: dict,
    last_timestamp: datetime,
    subject: str,
    body_template: str,
    tz_name: str,
    date_format: str,
) -> None:
    """Sends an internet-down alert via Telegram to a single recipient.

    Resolves ${NAME} and ${DATETIME_DOWN} placeholders in the body template, then
    combines subject and body into a single caption since Telegram's sendPhoto
    has no subject field.

    Args:
        recipient: Dict with 'name', 'bot_token', and 'chat_id' keys.
        last_timestamp: UTC timestamp of the last received heartbeat record.
        subject: Subject line (same value used for the email subject).
        body_template: Body template string with optional placeholders.
        tz_name: IANA timezone name used to render the placeholders.
        date_format: strftime pattern used to render the placeholders.
    """
    body = _resolve_template(body_template, {
        "NAME": recipient["name"],
        "DATETIME_DOWN": _format_datetime(last_timestamp, tz_name, date_format),
    })
    _send_telegram_message(recipient["bot_token"], recipient["chat_id"], f"{subject}\n\n{body}")


def _send_telegram_recovery_alert(
    recipient: dict,
    recovery_timestamp: datetime,
    started_at: datetime | None,
    duration_minutes: int | None,
    subject: str,
    body_template: str,
    tz_name: str,
    date_format: str,
) -> None:
    """Sends an internet-recovery alert via Telegram to a single recipient.

    Resolves ${NAME}, ${DATETIME_DOWN}, ${DATETIME_UP}, and ${TOTAL_TIME} placeholders
    in the body template, then combines subject and body into a single caption since
    Telegram's sendPhoto has no subject field.

    Args:
        recipient: Dict with 'name', 'bot_token', and 'chat_id' keys.
        recovery_timestamp: UTC timestamp when the internet was detected as recovered.
        started_at: UTC timestamp when the outage started, or None if unavailable.
        duration_minutes: Total outage duration in minutes, or None if unavailable.
        subject: Subject line (same value used for the email subject).
        body_template: Body template string with optional placeholders.
        tz_name: IANA timezone name used to render the placeholders.
        date_format: strftime pattern used to render the placeholders.
    """
    datetime_down = (
        _format_datetime(started_at, tz_name, date_format) if started_at else "unknown"
    )
    total_time = str(duration_minutes) if duration_minutes is not None else "unknown"
    body = _resolve_template(body_template, {
        "NAME": recipient["name"],
        "DATETIME_DOWN": datetime_down,
        "DATETIME_UP": _format_datetime(recovery_timestamp, tz_name, date_format),
        "TOTAL_TIME": total_time,
    })
    _send_telegram_message(recipient["bot_token"], recipient["chat_id"], f"{subject}\n\n{body}")


def _check_household(db: firestore.Client, household_id: str, household_data: dict) -> None:
    """Runs the outage check for a single household and sends alerts if needed.

    Reads the household's latest heartbeat document, compares its timestamp
    against the configured threshold, and sends Gmail and/or Telegram alerts
    on state transitions (down→up or up→down). Incident documents are created
    and closed accordingly. Alerts are sent to all configured recipients on
    each enabled channel, with per-recipient name substitution. Email
    recipients are only used when the household holds
    PERMISSION_EMAIL_ALERTS (see `_load_monitor_config`).

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household to check.
        household_data: The household's root document data (for its permissions).
    """
    config = _load_monitor_config(
        db, household_id, email_alerts_allowed=_has_permission(household_data, PERMISSION_EMAIL_ALERTS)
    )

    last_timestamp = _get_latest_heartbeat_timestamp(db, household_id)
    if last_timestamp is None:
        logger.warning("Household %s: no heartbeat documents found — skipping check", household_id)
        return

    now = datetime.now(timezone.utc)
    diff_minutes = (now - last_timestamp).total_seconds() / 60

    logger.info(
        "Household %s: last record %s — %.1f min ago (threshold: %d min)",
        household_id,
        _format_datetime(last_timestamp, config.timezone, config.date_format),
        diff_minutes,
        config.max_minutes,
    )

    internet_was_down, consecutive_down_checks = _read_monitor_state(db, household_id)

    if diff_minutes > config.max_minutes:
        if internet_was_down:
            logger.info("Household %s: internet still DOWN — no duplicate alert sent", household_id)
        else:
            consecutive_down_checks += 1
            if consecutive_down_checks >= DOWN_CONFIRMATION_CHECKS:
                logger.info("Household %s: internet appears DOWN — creating incident and sending alerts", household_id)
                _create_incident(db, household_id)
                _write_monitor_state(
                    db, household_id, internet_down=True, consecutive_down_checks=consecutive_down_checks
                )
                if config.notify_on_down:
                    try:
                        for recipient in config.recipients:
                            _send_down_alert(
                                recipient=recipient,
                                last_timestamp=last_timestamp,
                                diff_minutes=diff_minutes,
                                subject=config.subject_down,
                                body_template=config.body_down,
                                tz_name=config.timezone,
                                date_format=config.date_format,
                            )
                    except Exception as e:
                        logger.error("Household %s: email down-alert failed: %s", household_id, e)
                if config.notify_telegram_on_down:
                    try:
                        for recipient in config.telegram_recipients:
                            _send_telegram_down_alert(
                                recipient=recipient,
                                last_timestamp=last_timestamp,
                                subject=config.subject_down,
                                body_template=config.body_down,
                                tz_name=config.timezone,
                                date_format=config.date_format,
                            )
                    except Exception as e:
                        logger.error("Household %s: Telegram down-alert failed: %s", household_id, e)
            else:
                logger.info(
                    "Household %s: possible outage detected (%d/%d consecutive checks) — awaiting confirmation before alerting",
                    household_id,
                    consecutive_down_checks,
                    DOWN_CONFIRMATION_CHECKS,
                )
                _write_down_check_counter(db, household_id, consecutive_down_checks)
    else:
        if internet_was_down:
            logger.info("Household %s: internet is BACK — closing incident and sending recovery alerts", household_id)
            started_at, duration_minutes = _close_latest_incident(db, household_id)
            _write_monitor_state(db, household_id, internet_down=False, consecutive_down_checks=0)
            if config.notify_on_recovery:
                try:
                    for recipient in config.recipients:
                        _send_recovery_alert(
                            recipient=recipient,
                            recovery_timestamp=last_timestamp,
                            started_at=started_at,
                            duration_minutes=duration_minutes,
                            subject=config.subject_up,
                            body_template=config.body_up,
                            tz_name=config.timezone,
                            date_format=config.date_format,
                        )
                except Exception as e:
                    logger.error("Household %s: email recovery-alert failed: %s", household_id, e)
            if config.notify_telegram_on_recovery:
                try:
                    for recipient in config.telegram_recipients:
                        _send_telegram_recovery_alert(
                            recipient=recipient,
                            recovery_timestamp=last_timestamp,
                            started_at=started_at,
                            duration_minutes=duration_minutes,
                            subject=config.subject_up,
                            body_template=config.body_up,
                            tz_name=config.timezone,
                            date_format=config.date_format,
                        )
                except Exception as e:
                    logger.error("Household %s: Telegram recovery-alert failed: %s", household_id, e)
        else:
            if consecutive_down_checks:
                _write_down_check_counter(db, household_id, 0)
            logger.info("Household %s: internet is UP — nothing to do", household_id)


@functions_framework.http
def check_internet_status(request) -> tuple[str, int]:
    """Check every active household for a stale heartbeat and send alerts if needed.

    Lists active households (per ADR 0007) and runs `_check_household` for
    each one, isolating failures so that an error processing one household
    does not abort the check for the others.

    Args:
        request: HTTP request object provided by Cloud Functions runtime.

    Returns:
        A tuple of (response_body, http_status_code).
    """
    try:
        db = _get_firestore_client()
        households = _list_active_households(db)
        if not households:
            logger.warning("No active households found — skipping check")
            return "No active households", 200

        for household_id, household_data in households:
            try:
                _check_household(db, household_id, household_data)
            except Exception as exc:
                logger.exception("Household %s: unexpected error during check: %s", household_id, exc)

        return "OK", 200

    except Exception as exc:
        logger.exception("Unexpected error during internet status check: %s", exc)
        return f"Internal error: {exc}", 500


def _resolve_caller_ip(request) -> str:
    """Resolves the real caller IP address from an incoming HTTP request.

    Cloud Functions Gen2 runs on Cloud Run behind the Google Front End, so
    `request.remote_addr` reflects the GFE's internal address rather than the
    original client. The actual caller IP is the first entry in the
    comma-separated `X-Forwarded-For` header. Falls back to
    `request.remote_addr` if the header is absent.

    Args:
        request: HTTP request object provided by Cloud Functions runtime.

    Returns:
        The resolved caller IP address, or an empty string if unavailable.
    """
    forwarded_for = request.headers.get("X-Forwarded-For", "")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return request.remote_addr or ""


@functions_framework.http
def whoami(request) -> tuple[dict, int]:
    """Reports the caller's public IP address.

    Public, unauthenticated endpoint intended for the Rust client's heartbeat
    check — it lets the client discover the WAN IP it is currently reaching
    GCP from. Returns no sensitive data.

    Args:
        request: HTTP request object provided by Cloud Functions runtime.

    Returns:
        A tuple of (response_body, http_status_code), where response_body is
        a JSON-serializable dict of the form {"ip": "<caller's IP>"}.
    """
    ip = _resolve_caller_ip(request)
    return {"ip": ip}, 200


def _verify_firebase_token(request) -> dict | None:
    """Verifies the Firebase ID token in the request's Authorization header.

    Checks that the token is a valid, unexpired Firebase Auth token issued for
    this project (GCP_PROJECT_ID). Does not authorize the caller for any
    specific household — callers must separately check membership with
    `_is_household_member` before acting on a household's data (per ADR 0008).

    Args:
        request: HTTP request object provided by Cloud Functions runtime.

    Returns:
        The verified token claims (includes 'sub' as uid and 'email'), or
        None if the token is missing, malformed, or invalid.
    """
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    token = auth_header[len("Bearer "):]
    try:
        claims = google_id_token.verify_firebase_token(
            token, Request(), audience=os.environ["GCP_PROJECT_ID"]
        )
    except ValueError:
        return None
    if claims is None or not claims.get("email_verified"):
        return None
    return claims


def _find_member(db: firestore.Client, household_id: str, uid: str, email: str | None) -> dict | None:
    """Finds a household member's document data by uid or email.

    Membership is stored as a `households/{household_id}/members/{memberId}`
    subcollection (see ADR 0006), keyed by Firebase Auth `uid` once the
    member has signed in at least once, or by email while an invitation is
    still unclaimed (see ADR 0005) — never as an array field on the
    household's root document. Matches by uid first, falling back to email.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household to check membership against.
        uid: Firebase Auth UID of the caller, or "" if unavailable.
        email: Email of the caller, or None if unavailable.

    Returns:
        The matching member document's data, or None if the household
        doesn't exist or no member matches.
    """
    members_ref = _household_ref(db, household_id).collection("members")
    if uid:
        doc = members_ref.document(uid).get()
        if doc.exists:
            return doc.to_dict()
        for snap in members_ref.where("uid", "==", uid).limit(1).stream():
            return snap.to_dict()
    if email:
        doc = members_ref.document(email).get()
        if doc.exists:
            return doc.to_dict()
        for snap in members_ref.where("email", "==", email).limit(1).stream():
            return snap.to_dict()
    return None


def _find_household_id_for_invitee(db: firestore.Client, email: str) -> str | None:
    """Finds the household an email address already belongs to, if any.

    Used by `send_invite_email` to keep invites idempotent: an invitee who
    already owns (or was already invited into) a household must not get a
    second, duplicate one on re-invite. Matches by email since an
    unclaimed invite is keyed by email, and a claimed one still keeps its
    `email` field (see `HouseholdContextService.claimMembership`).

    Args:
        db: Authenticated Firestore client.
        email: Email address to look up across all households.

    Returns:
        The ID of the household containing a `members` document with this
        email, or None if the email isn't a member of any household.
    """
    for snap in db.collection_group("members").where("email", "==", email).limit(1).stream():
        return snap.reference.parent.parent.id
    return None


def _create_household_for_invitee(db: firestore.Client, household_id: str, invitee_email: str) -> None:
    """Creates a new, isolated household owned by an invited email address.

    Each invite grants its own private household (see ADR 0005/0006) — an
    invitee never joins the inviter's household, so no data is ever shared
    between them. The member document is keyed by email until the invitee's
    first login, at which point `HouseholdContextService.claimMembership`
    re-keys it under their Firebase Auth uid.

    Args:
        db: Authenticated Firestore client.
        household_id: ID to create the new household document under.
        invitee_email: Email address of the household's sole owner.
    """
    _household_ref(db, household_id).set(
        {"name": f"{invitee_email}'s household", "status": HOUSEHOLD_STATUS_ACTIVE, "api_keys": []}
    )
    _household_ref(db, household_id).collection("members").document(invitee_email).set(
        {"uid": "", "email": invitee_email, "role": "owner"}
    )


def _is_household_member(db: firestore.Client, household_id: str, uid: str, email: str | None) -> bool:
    """Checks whether a Firebase user is a member of a household.

    Returns False for a nonexistent household as well as for a real
    household the caller isn't a member of, so callers can return a uniform
    403 without leaking whether the household exists (per ADR 0008).

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household to check membership against.
        uid: Firebase Auth UID of the caller.
        email: Email of the caller, or None if unavailable.

    Returns:
        True if the caller is a member of the household, else False.
    """
    return _find_member(db, household_id, uid, email) is not None


def _get_member_role(db: firestore.Client, household_id: str, uid: str, email: str | None) -> str | None:
    """Returns a Firebase user's role within a household.

    Same lookup as `_is_household_member`, but returns the member's role
    instead of a bool so callers can additionally check for owner/admin
    privileges.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household to check membership against.
        uid: Firebase Auth UID of the caller.
        email: Email of the caller, or None if unavailable.

    Returns:
        The member's role (e.g. "owner", "admin", "member"), or None if the
        household does not exist or the caller isn't a member of it.
    """
    member = _find_member(db, household_id, uid, email)
    return member.get("role") if member else None


def _household_has_permission(db: firestore.Client, household_id: str, permission: str) -> bool:
    """Reads a household's root document and checks one of its permissions.

    Args:
        db: Authenticated Firestore client.
        household_id: ID of the household.
        permission: One of the PERMISSION_* keys.

    Returns:
        True when the household exists and holds the permission.
    """
    snapshot = _household_ref(db, household_id).get()
    return snapshot.exists and _has_permission(snapshot.to_dict() or {}, permission)


@functions_framework.http
def send_test_alert(request) -> tuple:
    """Sends a one-off test alert (email or Telegram) using draft settings values.

    Lets the Settings screen preview a channel's current subject/body template,
    timezone, and date format before saving — filled with synthetic sample data
    instead of pulling a real incident from Firestore. Requires a valid Firebase
    ID token (Authorization: Bearer <token>) belonging to a member of the
    target household; see _verify_firebase_token and _is_household_member.
    The email channel additionally requires the household to hold
    PERMISSION_EMAIL_ALERTS, since test emails go out through the platform
    owner's Gmail account to arbitrary addresses; Telegram is not gated.

    Args:
        request: HTTP request. JSON body:
            household_id: ID of the household the caller must be a member of.
            channel: "email" or "telegram".
            subject: Subject line (email) — prefixed with TEST_ALERT_PREFIX.
            body_template: Body template with ${NAME}/${DATETIME_DOWN}/
                ${DATETIME_UP}/${TOTAL_TIME} placeholders.
            timezone: IANA timezone name used to render the placeholders.
            date_format: strftime pattern used to render the placeholders.
            recipients: List of Recipient dicts (email channel) or
                TelegramRecipient dicts (telegram channel).

    Returns:
        A tuple of (response_body, http_status_code, headers).
    """
    if request.method == "OPTIONS":
        return "", 204, _CORS_HEADERS

    claims = _verify_firebase_token(request)
    if claims is None:
        return {"error": "Unauthorized"}, 401, _CORS_HEADERS

    payload = request.get_json(silent=True) or {}
    household_id = payload.get("household_id")

    db = _get_firestore_client()
    if not household_id or not _is_household_member(db, household_id, claims.get("sub"), claims.get("email")):
        return {"error": "Forbidden"}, 403, _CORS_HEADERS

    caller_email = claims.get("email")
    channel = payload.get("channel")
    subject = str(payload.get("subject", ""))
    body_template = str(payload.get("body_template", ""))
    tz_name = str(payload.get("timezone") or DEFAULT_TIMEZONE)
    date_format = str(payload.get("date_format") or DEFAULT_DATE_FORMAT)
    recipients = payload.get("recipients") or []

    if channel not in ("email", "telegram") or not recipients:
        return {"error": "Invalid request"}, 400, _CORS_HEADERS

    if channel == "email" and not _household_has_permission(db, household_id, PERMISSION_EMAIL_ALERTS):
        logger.warning("Test email blocked for household %s: email alerts not permitted", household_id)
        return {"error": "Email alerts not permitted"}, 403, _CORS_HEADERS

    now = datetime.now(timezone.utc)
    started_at = now - timedelta(minutes=TEST_ALERT_DOWNTIME_MINUTES)
    test_subject = f"{TEST_ALERT_PREFIX}{subject}"

    sent = 0
    try:
        for recipient in recipients:
            body = _resolve_template(body_template, {
                "NAME": recipient.get("name", ""),
                "DATETIME_DOWN": _format_datetime(started_at, tz_name, date_format),
                "DATETIME_UP": _format_datetime(now, tz_name, date_format),
                "TOTAL_TIME": str(TEST_ALERT_DOWNTIME_MINUTES),
            })
            if channel == "email":
                _send_email(to=recipient["email"], subject=test_subject, body=body)
            else:
                _send_telegram_message(
                    recipient["bot_token"], recipient["chat_id"], f"{test_subject}\n\n{body}"
                )
            sent += 1
    except Exception as e:
        logger.error("Test %s alert failed: %s", channel, e)
        return {"error": str(e)}, 502, _CORS_HEADERS

    logger.info("Test %s alert sent by %s to %d recipient(s)", channel, caller_email, sent)
    return {"ok": True, "sent": sent}, 200, _CORS_HEADERS


@functions_framework.http
def send_invite_email(request) -> tuple:
    """Invites an email address into its own new, isolated household.

    Lets the platform admin screen invite someone by email. Each invitee
    gets a brand-new household with themselves as its sole `owner` — no
    data (speedtest results, IPs, monitor config) is ever shared with
    anyone else. Restricted to `SUPER_ADMIN_EMAIL`: onboarding a new
    account is a platform-wide action, not a per-household one (see
    `list_households`). Re-inviting an email that already belongs to a
    household is idempotent: no duplicate household is created, the invite
    email is just resent.

    Args:
        request: HTTP request. JSON body:
            member_email: Email of the person to invite.

    Returns:
        A tuple of (response_body, http_status_code, headers).
    """
    if request.method == "OPTIONS":
        return "", 204, _CORS_HEADERS

    claims = _verify_firebase_token(request)
    if claims is None:
        return {"error": "Unauthorized"}, 401, _CORS_HEADERS

    if not SUPER_ADMIN_EMAIL or claims.get("email") != SUPER_ADMIN_EMAIL:
        return {"error": "Forbidden"}, 403, _CORS_HEADERS

    payload = request.get_json(silent=True) or {}
    member_email = payload.get("member_email")

    if not member_email:
        return {"error": "Invalid request"}, 400, _CORS_HEADERS

    db = _get_firestore_client()
    invitee_household_id = _find_household_id_for_invitee(db, member_email)
    if invitee_household_id is None:
        invitee_household_id = str(uuid.uuid4())
        _create_household_for_invitee(db, invitee_household_id, member_email)

    try:
        _send_email(to=member_email, subject=INVITE_EMAIL_SUBJECT, body=INVITE_EMAIL_BODY)
    except Exception as e:
        logger.error("Invite email to %s failed: %s", member_email, e)
        return {"error": str(e)}, 502, _CORS_HEADERS

    logger.info(
        "Invite processed for %s (household %s) by %s", member_email, invitee_household_id, claims.get("email")
    )
    return {"ok": True, "household_id": invitee_household_id}, 200, _CORS_HEADERS


@functions_framework.http
def issue_api_key(request) -> tuple:
    """Issues a new ingest API key for a household, self-service from the UI.

    Lets an owner/admin generate their own Rust client API key from the
    Client screen instead of relying on an operator running
    `scripts/issue_api_key.py` manually. The raw key is returned exactly
    once in the response body and is never logged or persisted in clear
    text — only its SHA-256 hash is stored, in `households/{id}.api_keys[]`
    (see ADR 0004/0010 and `api_keys.py`).

    Requires a valid Firebase ID token (Authorization: Bearer <token>)
    belonging to an owner/admin of the target household. `household_id` in
    the body only selects which household to act on — it never grants
    authorization by itself; the caller's membership and role are always
    revalidated against it.

    Args:
        request: HTTP request. JSON body:
            household_id: ID of the household the caller must manage.
            label: Optional human-readable label for the new key.

    Returns:
        A tuple of (response_body, http_status_code, headers).
    """
    if request.method == "OPTIONS":
        return "", 204, _CORS_HEADERS

    claims = _verify_firebase_token(request)
    if claims is None:
        return {"error": "Unauthorized"}, 401, _CORS_HEADERS

    payload = request.get_json(silent=True) or {}
    household_id = payload.get("household_id")
    label = payload.get("label")

    if not household_id:
        return {"error": "Invalid request"}, 400, _CORS_HEADERS

    db = _get_firestore_client()
    caller_role = _get_member_role(db, household_id, claims.get("sub"), claims.get("email"))
    if caller_role not in _MANAGE_ROLES:
        return {"error": "Forbidden"}, 403, _CORS_HEADERS

    try:
        raw_key = api_keys.issue_key(db, household_id, label, dry_run=False)
    except ValueError:
        return {"error": "Forbidden"}, 403, _CORS_HEADERS
    except Exception as e:
        logger.exception("Failed to issue API key for household %s: %s", household_id, e)
        return {"error": "Internal error"}, 500, _CORS_HEADERS

    logger.info("New API key issued for household %s by %s", household_id, claims.get("email"))
    return {"api_key": raw_key, "label": label or ""}, 200, _CORS_HEADERS


def _owner_emails_by_household(db: firestore.Client) -> dict[str, str]:
    """Maps every household to its owner's email in a single Firestore query.

    Replaces one `members` stream per household with a single
    `collectionGroup` query across all households' `members` subcollections,
    filtered to `role == "owner"` — avoids the N+1 read pattern that made
    `list_households` slow to load on the admin screen.

    Args:
        db: Authenticated Firestore client.

    Returns:
        Dict mapping household ID to its owner's email. Households with no
        `owner`-role member (not expected in normal operation) are absent.
    """
    owners_query = db.collection_group("members").where("role", "==", "owner")
    return {
        snap.reference.parent.parent.id: snap.to_dict().get("email")
        for snap in owners_query.stream()
    }


@functions_framework.http
def list_households(request) -> tuple:
    """Lists every household on the platform, for the super-admin overview.

    Restricted to `SUPER_ADMIN_EMAIL` (see ADR: platform-wide oversight is a
    separate concern from per-household owner/admin roles — it lets the
    platform owner see who is using the system without seeing any
    household's private data, i.e. no speedtest/incident/IP data is
    returned here, only account-level metadata).

    Args:
        request: HTTP request. GET, no body. Requires a valid Firebase ID
            token (Authorization: Bearer <token>) belonging to the
            super-admin.

    Returns:
        A tuple of (response_body, http_status_code, headers), where the
        body is `{"households": [{"id", "name", "status", "owner_email",
        "api_key_count", "permissions"}, ...]}`, where `permissions` maps
        every known PERMISSION_* key to a bool.
    """
    if request.method == "OPTIONS":
        return "", 204, _CORS_HEADERS

    claims = _verify_firebase_token(request)
    if claims is None:
        return {"error": "Unauthorized"}, 401, _CORS_HEADERS

    if not SUPER_ADMIN_EMAIL or claims.get("email") != SUPER_ADMIN_EMAIL:
        return {"error": "Forbidden"}, 403, _CORS_HEADERS

    db = _get_firestore_client()
    owner_emails = _owner_emails_by_household(db)
    households = []
    for snap in db.collection(COLLECTION_HOUSEHOLDS).stream():
        data = snap.to_dict()
        households.append(
            {
                "id": snap.id,
                "name": data.get("name", ""),
                "status": data.get("status", ""),
                "owner_email": owner_emails.get(snap.id),
                "api_key_count": len(data.get("api_keys", [])),
                "permissions": {name: _has_permission(data, name) for name in sorted(_VALID_PERMISSIONS)},
            }
        )

    return {"households": households}, 200, _CORS_HEADERS


@functions_framework.http
def set_household_status(request) -> tuple:
    """Activates or deactivates a household, for the super-admin overview.

    Deactivating a household stops it being counted by the periodic outage
    check (see `_list_active_households`) and makes `ingest_heartbeat`/
    `ingest_speedtest` reject its client's data (see `ingest.py`), and the
    frontend additionally signs out and denies login to a user whose only
    household(s) are inactive (see `HouseholdContextService`). No data is
    deleted — reactivating restores normal operation immediately.

    Restricted to `SUPER_ADMIN_EMAIL`, same as `list_households`.

    Args:
        request: HTTP request. JSON body:
            household_id: ID of the household to update.
            status: New status, either "active" or "inactive".

    Returns:
        A tuple of (response_body, http_status_code, headers).
    """
    if request.method == "OPTIONS":
        return "", 204, _CORS_HEADERS

    claims = _verify_firebase_token(request)
    if claims is None:
        return {"error": "Unauthorized"}, 401, _CORS_HEADERS

    if not SUPER_ADMIN_EMAIL or claims.get("email") != SUPER_ADMIN_EMAIL:
        return {"error": "Forbidden"}, 403, _CORS_HEADERS

    payload = request.get_json(silent=True) or {}
    household_id = payload.get("household_id")
    status = payload.get("status")

    if not household_id or status not in _VALID_HOUSEHOLD_STATUSES:
        return {"error": "Invalid request"}, 400, _CORS_HEADERS

    db = _get_firestore_client()
    household_ref = _household_ref(db, household_id)
    if not household_ref.get().exists:
        return {"error": "Household not found"}, 404, _CORS_HEADERS

    household_ref.update({"status": status})

    logger.info("Household %s status set to %s by %s", household_id, status, claims.get("email"))
    return {"ok": True}, 200, _CORS_HEADERS


def _json_object_body(request) -> dict:
    """Decodes the request JSON body as a dict, returning {} for invalid or non-object bodies.

    Args:
        request: HTTP request object provided by the Cloud Functions runtime.

    Returns:
        The decoded JSON object, or an empty dict if the body is missing,
        malformed, or not a JSON object (e.g. a JSON array).
    """
    raw = request.get_json(silent=True)
    return raw if isinstance(raw, dict) else {}


def _parse_permission_changes(raw: object) -> dict[str, bool] | None:
    """Validates the `permissions` object sent to `set_household_permissions`.

    Args:
        raw: The decoded `permissions` value from the request body.

    Returns:
        The requested changes, or None when the value is not a non-empty
        object whose keys are all known permissions with boolean values.
    """
    if not isinstance(raw, dict) or not raw:
        return None
    if any(name not in _VALID_PERMISSIONS or not isinstance(value, bool) for name, value in raw.items()):
        return None
    return dict(raw)


@functions_framework.http
def set_household_permissions(request) -> tuple:
    """Grants or revokes per-household permissions, for the super-admin overview.

    Permissions live in `households/{id}.permissions` and default to off
    (see PERMISSION_*). Households cannot change their own permissions:
    `firestore.rules` gives members no write access to the household's root
    document, so this super-admin-only function is the single writer.
    Only the keys sent are changed; other permissions are left untouched.
    Revoking PERMISSION_DDNS also releases the household's hostname (DNS
    records, reservation and history) so it stops pointing at the
    household's IP; a DNS provider failure is reported as
    `"ddns_cleanup": "failed"` without undoing the permission change.

    Restricted to `SUPER_ADMIN_EMAIL`, same as `list_households`.

    Args:
        request: HTTP request. JSON body:
            household_id: ID of the household to update.
            permissions: Object mapping permission names (e.g.
                "email_alerts") to booleans.

    Returns:
        A tuple of (response_body, http_status_code, headers).
    """
    if request.method == "OPTIONS":
        return "", 204, _CORS_HEADERS

    claims = _verify_firebase_token(request)
    if claims is None:
        return {"error": "Unauthorized"}, 401, _CORS_HEADERS

    if not SUPER_ADMIN_EMAIL or claims.get("email") != SUPER_ADMIN_EMAIL:
        return {"error": "Forbidden"}, 403, _CORS_HEADERS

    payload = _json_object_body(request)
    household_id = payload.get("household_id")
    changes = _parse_permission_changes(payload.get("permissions"))

    if not household_id or changes is None:
        return {"error": "Invalid request"}, 400, _CORS_HEADERS

    db = _get_firestore_client()
    household_ref = _household_ref(db, household_id)
    if not household_ref.get().exists:
        return {"error": "Household not found"}, 404, _CORS_HEADERS

    household_ref.update({f"permissions.{name}": value for name, value in changes.items()})
    logger.info("Household %s permissions updated to %s by %s", household_id, changes, claims.get("email"))

    response = {"ok": True}
    if changes.get(PERMISSION_DDNS) is False:
        response["ddns_cleanup"] = _release_ddns_best_effort(db, household_id)
    return response, 200, _CORS_HEADERS


def _ddns_provider_or_none(settings: ddns.DdnsSettings) -> ddns.DnsProvider | None:
    """Builds the configured DNS provider, or None when DDNS is not configured.

    Args:
        settings: Loaded DDNS settings.

    Returns:
        The provider, or None if DDNS is disabled or misconfigured.
    """
    try:
        return ddns.build_dns_provider(settings, os.environ.get("GCP_PROJECT_ID", ""))
    except ddns.DdnsValidationError:
        return None


def _release_ddns_best_effort(db: firestore.Client, household_id: str) -> str:
    """Releases a household's DDNS hostname, logging instead of raising on provider errors.

    Args:
        db: Authenticated Firestore client.
        household_id: Household whose hostname is released.

    Returns:
        "done" on success, "failed" if the DNS provider rejected the deletion.
    """
    provider = _ddns_provider_or_none(ddns.load_settings())
    try:
        ddns.release_household_ddns(db, provider, household_id)
    except ddns.DdnsProviderError as exc:
        logger.error("Household %s: DDNS cleanup failed: %s", household_id, exc)
        return "failed"
    return "done"


# CORS headers for update_ddns, which the SPA calls with GET and POST.
_DDNS_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type",
}

DDNS_ACTION_UPDATE = "update"
DDNS_ACTION_RELEASE = "release"
DDNS_ACTION_SET_INTERVAL = "set_interval"


@dataclass(frozen=True)
class DdnsCaller:
    """An authenticated caller of `update_ddns`.

    Attributes:
        household_id: Household the request acts on.
        source: ddns.SOURCE_CLIENT (ingest API key) or ddns.SOURCE_WEB (Firebase user).
        can_manage: Whether the caller may rename or release the hostname
            (owner/admin web users; never the client).
        is_super_admin: Whether the caller is the platform super-admin,
            who may use reserved labels.
    """

    household_id: str
    source: str
    can_manage: bool
    is_super_admin: bool


def _authenticate_ddns_caller(db: firestore.Client, request) -> tuple[DdnsCaller | None, tuple | None]:
    """Authenticates an `update_ddns` request by API key or Firebase ID token.

    The Rust client sends `Authorization: ApiKey <key>` (the household's
    ingest key, resolved exactly like ingest.py does). The SPA sends
    `Authorization: Bearer <Firebase ID token>` plus `household_id` (query
    string on GET, JSON body on POST); its membership is always revalidated.

    Args:
        db: Authenticated Firestore client.
        request: HTTP request object.

    Returns:
        (caller, None) on success, or (None, (body, status)) on failure.
    """
    api_key = _extract_api_key(request)
    if api_key is not None:
        household_id = _resolve_household_id(db, api_key)
        if household_id is None:
            return None, ({"error": "Invalid or revoked API key"}, 401)
        return DdnsCaller(household_id, ddns.SOURCE_CLIENT, can_manage=False, is_super_admin=False), None

    claims = _verify_firebase_token(request)
    if claims is None:
        return None, ({"error": "Unauthorized"}, 401)

    if request.method == "GET":
        household_id = request.args.get("household_id")
    else:
        household_id = _json_object_body(request).get("household_id")
    role = _get_member_role(db, household_id, claims.get("sub"), claims.get("email")) if household_id else None
    if role is None:
        return None, ({"error": "Forbidden"}, 403)

    is_super_admin = bool(SUPER_ADMIN_EMAIL) and claims.get("email") == SUPER_ADMIN_EMAIL
    return DdnsCaller(household_id, ddns.SOURCE_WEB, role in _MANAGE_ROLES, is_super_admin), None


def _split_caller_ip(raw_ip: str) -> tuple[str | None, str | None]:
    """Classifies the caller's IP as (ipv4, ipv6).

    Args:
        raw_ip: IP string as resolved by `_resolve_caller_ip`.

    Returns:
        (ip, None) for IPv4, (None, ip) for IPv6, (None, None) when empty.
    """
    cleaned = (raw_ip or "").strip()
    if not cleaned:
        return None, None
    return (None, cleaned) if ":" in cleaned else (cleaned, None)


def _ddns_update(db: firestore.Client, request, caller: DdnsCaller, payload: dict) -> tuple[dict, int]:
    """Handles `update_ddns`'s "update" action.

    Only owner/admin web users may set `subdomain`; the client only reports
    IPs. `use_caller_ip: true` takes the IP the request came from, which lets
    the SPA point the hostname at the device it is open on.

    Args:
        db: Authenticated Firestore client.
        request: HTTP request object (for the caller's IP).
        caller: The authenticated caller.
        payload: Decoded JSON body.

    Returns:
        A (body, status) tuple.
    """
    subdomain = payload.get("subdomain")
    if subdomain is not None and not caller.can_manage:
        return {"error": "Forbidden"}, 403

    ipv4, ipv6 = payload.get("ipv4"), payload.get("ipv6")
    if payload.get("use_caller_ip") is True and not ipv4 and not ipv6:
        ipv4, ipv6 = _split_caller_ip(_resolve_caller_ip(request))

    settings = ddns.load_settings()
    try:
        provider = ddns.build_dns_provider(settings, os.environ.get("GCP_PROJECT_ID", ""))
        result = ddns.sync_household_record(
            db, provider, settings, caller.household_id, subdomain, ipv4, ipv6,
            source=caller.source, exempt_from_reserved=caller.is_super_admin,
        )
    except ddns.DdnsValidationError as exc:
        return {"error": str(exc)}, 400
    except ddns.DdnsConflictError as exc:
        return {"error": str(exc)}, 409
    except ddns.DdnsProviderError as exc:
        logger.error("Household %s: DDNS provider error: %s", caller.household_id, exc)
        return {"error": "DNS provider error"}, 502
    return result, 200


def _ddns_set_interval(db: firestore.Client, caller: DdnsCaller, payload: dict) -> tuple[dict, int]:
    """Handles `update_ddns`'s "set_interval" action (owner/admin only).

    Args:
        db: Authenticated Firestore client.
        caller: The authenticated caller.
        payload: Decoded JSON body with `interval_minutes`.

    Returns:
        A (body, status) tuple.
    """
    if not caller.can_manage:
        return {"error": "Forbidden"}, 403
    try:
        interval = ddns.set_interval_minutes(db, caller.household_id, payload.get("interval_minutes"))
    except ddns.DdnsValidationError as exc:
        return {"error": str(exc)}, 400
    return {"ok": True, "interval_minutes": interval}, 200


@functions_framework.http
def update_ddns(request) -> tuple:
    """Reads or updates a household's DDNS hostname (ADR 0012).

    Requires the household to hold PERMISSION_DDNS. Authenticated either by
    the household's ingest API key (Rust client) or by a member's Firebase
    ID token (SPA); see `_authenticate_ddns_caller`.

    - GET: non-sensitive status, also used by the client as its remote
      configuration (`enabled`, `interval_minutes`, last known IPs).
    - POST `{"action": "update", "ipv4"?, "ipv6"?, "use_caller_ip"?, "subdomain"?}`:
      validates and syncs the A/AAAA records, writing only on change.
    - POST `{"action": "release"}` (owner/admin only): deletes the hostname.
    - POST `{"action": "set_interval", "interval_minutes": n}` (owner/admin
      only): sets how often the client checks its IP.

    Args:
        request: HTTP request object provided by Cloud Functions runtime.

    Returns:
        A tuple of (response_body, http_status_code, headers).
    """
    if request.method == "OPTIONS":
        return "", 204, _DDNS_CORS_HEADERS
    if request.method not in ("GET", "POST"):
        return {"error": "Method not allowed"}, 405, _DDNS_CORS_HEADERS

    db = _get_firestore_client()
    caller, auth_error = _authenticate_ddns_caller(db, request)
    if auth_error is not None:
        return (*auth_error, _DDNS_CORS_HEADERS)
    if not _household_has_permission(db, caller.household_id, PERMISSION_DDNS):
        return {"error": "DDNS not permitted"}, 403, _DDNS_CORS_HEADERS

    if request.method == "GET":
        status = ddns.get_status(db, caller.household_id, ddns.load_settings())
        return {**status, "can_manage": caller.can_manage}, 200, _DDNS_CORS_HEADERS

    payload = _json_object_body(request)
    action = payload.get("action", DDNS_ACTION_UPDATE)
    if action == DDNS_ACTION_UPDATE:
        return (*_ddns_update(db, request, caller, payload), _DDNS_CORS_HEADERS)
    if action == DDNS_ACTION_RELEASE:
        if not caller.can_manage:
            return {"error": "Forbidden"}, 403, _DDNS_CORS_HEADERS
        if _release_ddns_best_effort(db, caller.household_id) == "failed":
            return {"error": "DNS provider error"}, 502, _DDNS_CORS_HEADERS
        return {"ok": True}, 200, _DDNS_CORS_HEADERS
    if action == DDNS_ACTION_SET_INTERVAL:
        return (*_ddns_set_interval(db, caller, payload), _DDNS_CORS_HEADERS)
    return {"error": "Unknown action"}, 400, _DDNS_CORS_HEADERS
