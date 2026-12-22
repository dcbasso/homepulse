"""Tests for per-household permissions in main.py (ADR 0011).

Covers the email-alerts permission end to end: how the outage check picks
email recipients (never the platform owner's address, nothing at all without
the permission), the gate on test emails, and the super-admin endpoints that
read and change permissions. Uses an in-memory Firestore stand-in, so no
emulator or live project is needed.
"""

import pytest

import main

SUPER_ADMIN = "admin@example.com"
OWNER = "owner@example.com"


class FakeSnapshot:
    """Stand-in for a `firestore.DocumentSnapshot`."""

    def __init__(self, reference: "FakeDocumentRef", data: dict | None):
        self.reference = reference
        self.id = reference.id
        self.exists = data is not None
        self._data = data

    def to_dict(self) -> dict | None:
        return None if self._data is None else dict(self._data)


class FakeDocumentRef:
    """Stand-in for a `firestore.DocumentReference` over a path-keyed dict."""

    def __init__(self, store: dict, path: str):
        self._store = store
        self.path = path
        self.id = path.rsplit("/", 1)[-1]

    def get(self) -> FakeSnapshot:
        return FakeSnapshot(self, self._store.get(self.path))

    def collection(self, name: str) -> "FakeQuery":
        return FakeQuery(self._store, f"{self.path}/{name}")

    def set(self, data: dict, merge: bool = False) -> None:
        base = dict(self._store.get(self.path) or {}) if merge else {}
        base.update(data)
        self._store[self.path] = base

    def update(self, fields: dict) -> None:
        data = self._store[self.path]
        for dotted, value in fields.items():
            target = data
            *parents, leaf = dotted.split(".")
            for parent in parents:
                target = target.setdefault(parent, {})
            target[leaf] = value


class FakeQuery:
    """Stand-in for a collection reference / query with equality filters."""

    def __init__(self, store: dict, path: str, filters=(), max_results=None):
        self._store = store
        self._path = path
        self._filters = filters
        self._limit = max_results

    def document(self, document_id: str) -> FakeDocumentRef:
        return FakeDocumentRef(self._store, f"{self._path}/{document_id}")

    def where(self, field: str, op: str, value) -> "FakeQuery":
        assert op == "=="
        return FakeQuery(self._store, self._path, self._filters + ((field, value),), self._limit)

    def limit(self, count: int) -> "FakeQuery":
        return FakeQuery(self._store, self._path, self._filters, count)

    def stream(self):
        prefix = self._path + "/"
        matches = [
            FakeSnapshot(FakeDocumentRef(self._store, path), data)
            for path, data in sorted(self._store.items())
            if path.startswith(prefix)
            and "/" not in path[len(prefix):]
            and all(data.get(field) == value for field, value in self._filters)
        ]
        return matches[: self._limit] if self._limit is not None else matches


class FakeDb:
    """Stand-in for `firestore.Client` backed by a `{path: data}` dict."""

    def __init__(self, store: dict):
        self.store = store

    def collection(self, name: str) -> FakeQuery:
        return FakeQuery(self.store, name)


class FakeRequest:
    """Minimal Flask-like request with a JSON body."""

    def __init__(self, body: dict | None = None, method: str = "POST"):
        self.method = method
        self.headers = {}
        self._body = body

    def get_json(self, silent: bool = False):
        return self._body


def _household(permissions: dict | None = None) -> dict:
    data = {"name": "Home", "status": "active", "api_keys": []}
    if permissions is not None:
        data["permissions"] = permissions
    return data


def _store(permissions: dict | None = None, config: dict | None = None) -> dict:
    store = {
        "households/h1": _household(permissions),
        "households/h1/members/u-owner": {"uid": "u-owner", "email": OWNER, "role": "owner"},
        "households/h1/members/u-member": {"uid": "u-member", "email": "member@example.com", "role": "member"},
    }
    if config is not None:
        store["households/h1/monitor_config/current"] = config
    return store


TELEGRAM = [{"name": "Phone", "bot_token": "t", "chat_id": "1"}]


@pytest.mark.parametrize(
    "household,expected",
    [
        ({}, False),
        ({"permissions": None}, False),
        ({"permissions": {}}, False),
        ({"permissions": {"email_alerts": "true"}}, False),
        ({"permissions": {"email_alerts": 1}}, False),
        ({"permissions": {"email_alerts": False}}, False),
        ({"permissions": {"email_alerts": True}}, True),
    ],
)
def test_has_permission_requires_explicit_true(household, expected):
    assert main._has_permission(household, main.PERMISSION_EMAIL_ALERTS) is expected


def test_without_permission_configured_emails_are_dropped_but_telegram_kept():
    db = FakeDb(_store(config={"alert_emails": ["someone@example.com"], "telegram_recipients": TELEGRAM}))
    config = main._load_monitor_config(db, "h1", email_alerts_allowed=False)
    assert config.recipients == []
    assert config.telegram_recipients == TELEGRAM


def test_without_permission_and_without_config_no_email_is_sent():
    db = FakeDb(_store())
    config = main._load_monitor_config(db, "h1", email_alerts_allowed=False)
    assert config.recipients == []


def test_with_permission_configured_recipients_are_used():
    db = FakeDb(_store(config={"alert_emails": ["someone@example.com"], "recipient_names": {"someone@example.com": "S"}}))
    config = main._load_monitor_config(db, "h1", email_alerts_allowed=True)
    assert config.recipients == [{"email": "someone@example.com", "name": "S"}]


def test_with_permission_and_no_recipients_falls_back_to_household_owner():
    db = FakeDb(_store(config={"alert_emails": []}))
    config = main._load_monitor_config(db, "h1", email_alerts_allowed=True)
    assert config.recipients == [{"email": OWNER, "name": ""}]


def test_with_permission_and_missing_config_falls_back_to_household_owner():
    db = FakeDb(_store())
    config = main._load_monitor_config(db, "h1", email_alerts_allowed=True)
    assert config.recipients == [{"email": OWNER, "name": ""}]


def test_legacy_single_alert_email_field_is_still_honored():
    db = FakeDb(_store(config={"alert_email": "legacy@example.com"}))
    config = main._load_monitor_config(db, "h1", email_alerts_allowed=True)
    assert config.recipients == [{"email": "legacy@example.com", "name": ""}]


def test_list_active_households_returns_data_for_permission_checks():
    db = FakeDb({"households/a": _household({"email_alerts": True}), "households/b": {"status": "inactive"}})
    assert main._list_active_households(db) == [("a", _household({"email_alerts": True}))]


@pytest.fixture
def test_alert_env(monkeypatch):
    """Wires send_test_alert to a fake DB and records outgoing messages."""
    sent = {"email": [], "telegram": []}
    monkeypatch.setattr(main, "_verify_firebase_token", lambda request: {"sub": "u-member", "email": "member@example.com"})
    monkeypatch.setattr(main, "_send_email", lambda to, subject, body: sent["email"].append(to))
    monkeypatch.setattr(main, "_send_telegram_message", lambda token, chat, caption: sent["telegram"].append(chat))

    def use_store(store: dict) -> None:
        monkeypatch.setattr(main, "_get_firestore_client", lambda: FakeDb(store))

    return sent, use_store


def _test_alert_body(channel: str) -> dict:
    recipients = [{"email": "anyone@example.com", "name": ""}] if channel == "email" else TELEGRAM
    return {"household_id": "h1", "channel": channel, "subject": "s", "body_template": "b", "recipients": recipients}


def test_test_email_is_forbidden_without_permission(test_alert_env):
    sent, use_store = test_alert_env
    use_store(_store())
    body, status, _ = main.send_test_alert(FakeRequest(_test_alert_body("email")))
    assert status == 403
    assert body == {"error": "Email alerts not permitted"}
    assert sent["email"] == []


def test_test_email_is_sent_with_permission(test_alert_env):
    sent, use_store = test_alert_env
    use_store(_store({"email_alerts": True}))
    _, status, _ = main.send_test_alert(FakeRequest(_test_alert_body("email")))
    assert status == 200
    assert sent["email"] == ["anyone@example.com"]


def test_test_telegram_is_never_gated(test_alert_env):
    sent, use_store = test_alert_env
    use_store(_store())
    _, status, _ = main.send_test_alert(FakeRequest(_test_alert_body("telegram")))
    assert status == 200
    assert sent["telegram"] == ["1"]


def test_test_alert_still_requires_membership(test_alert_env):
    sent, use_store = test_alert_env
    store = _store({"email_alerts": True})
    del store["households/h1/members/u-member"]
    use_store(store)
    _, status, _ = main.send_test_alert(FakeRequest(_test_alert_body("email")))
    assert status == 403
    assert sent["email"] == []


@pytest.fixture
def admin_env(monkeypatch):
    """Wires the super-admin endpoints to a fake DB; returns a caller setter and the DB."""
    monkeypatch.setattr(main, "SUPER_ADMIN_EMAIL", SUPER_ADMIN)
    db = FakeDb(_store())
    monkeypatch.setattr(main, "_get_firestore_client", lambda: db)

    def call_as(email: str) -> None:
        monkeypatch.setattr(main, "_verify_firebase_token", lambda request: {"sub": "x", "email": email})

    return call_as, db


def test_set_permissions_grants_and_revokes(admin_env):
    call_as, db = admin_env
    call_as(SUPER_ADMIN)

    _, status, _ = main.set_household_permissions(FakeRequest({"household_id": "h1", "permissions": {"email_alerts": True}}))
    assert status == 200
    assert db.store["households/h1"]["permissions"] == {"email_alerts": True}

    main.set_household_permissions(FakeRequest({"household_id": "h1", "permissions": {"email_alerts": False}}))
    assert db.store["households/h1"]["permissions"] == {"email_alerts": False}


def test_set_permissions_is_super_admin_only(admin_env):
    call_as, db = admin_env
    call_as(OWNER)
    _, status, _ = main.set_household_permissions(FakeRequest({"household_id": "h1", "permissions": {"email_alerts": True}}))
    assert status == 403
    assert "permissions" not in db.store["households/h1"]


@pytest.mark.parametrize(
    "permissions",
    [None, {}, [], {"email_alerts": "yes"}, {"unknown": True}, {"email_alerts": True, "admin": True}],
)
def test_set_permissions_rejects_invalid_bodies(admin_env, permissions):
    call_as, db = admin_env
    call_as(SUPER_ADMIN)
    _, status, _ = main.set_household_permissions(FakeRequest({"household_id": "h1", "permissions": permissions}))
    assert status == 400
    assert "permissions" not in db.store["households/h1"]


def test_set_permissions_returns_404_for_unknown_household(admin_env):
    call_as, _ = admin_env
    call_as(SUPER_ADMIN)
    _, status, _ = main.set_household_permissions(FakeRequest({"household_id": "ghost", "permissions": {"email_alerts": True}}))
    assert status == 404


def test_list_households_reports_permissions(admin_env, monkeypatch):
    call_as, db = admin_env
    call_as(SUPER_ADMIN)
    monkeypatch.setattr(main, "_owner_emails_by_household", lambda _db: {"h1": OWNER})
    body, status, _ = main.list_households(FakeRequest(method="GET"))
    assert status == 200
    assert body["households"][0]["permissions"] == {"email_alerts": False}
