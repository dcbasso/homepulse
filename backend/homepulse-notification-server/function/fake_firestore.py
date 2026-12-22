"""In-memory stand-in for the subset of `google.cloud.firestore` the tests use.

Documents live in a `{path: data}` dict (e.g. `"households/h1/members/u1"`),
so tests can seed state and assert on it directly without an emulator.
"""

import itertools

from google.api_core.exceptions import AlreadyExists

_auto_ids = itertools.count(1)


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

    def create(self, data: dict) -> None:
        if self.path in self._store:
            raise AlreadyExists(self.path)
        self._store[self.path] = dict(data)

    def delete(self) -> None:
        self._store.pop(self.path, None)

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

    def add(self, data: dict):
        ref = self.document(f"auto-{next(_auto_ids)}")
        ref.set(data)
        return None, ref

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
