from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
from threading import Barrier
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from pythoncontent.content_schema import validated_document
from pythoncontent.database import MockDatabase, PostgresDatabase
from pythoncontent.mock_data import sample_documents


def document():
    return next(data for data in sample_documents().values() if data["slug"] == "elon-musk")


def versions():
    from pythoncontent import content_versions
    return content_versions


def test_etag_is_strong_canonical_and_covers_nested_content():
    payload = document()
    normalized = validated_document(payload)
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    expected = '"' + hashlib.sha256(canonical.encode("utf-8")).hexdigest() + '"'
    assert versions().document_etag(payload) == expected
    assert versions().document_etag(dict(reversed(list(payload.items())))) == expected
    changed = deepcopy(payload)
    changed["facts"][0]["value"] = "Changed nested fact — résumé"
    assert versions().document_etag(changed) != expected
    with pytest.raises(ValidationError):
        versions().document_etag({"slug": "incomplete"})


def test_mock_create_validates_and_isolates_a_stable_id():
    payload = document()
    store = MockDatabase()
    result = store.create(payload)
    assert result == validated_document(payload)
    assert list(store.documents) == [uuid5(NAMESPACE_URL, "pythoncontent:biography:elon-musk")]
    payload["facts"][0]["value"] = "caller mutation"
    result["facts"][0]["value"] = "result mutation"
    assert store.get_by_slug("elon-musk")["facts"][0]["value"] == "June 28, 1971"


def test_mock_create_duplicate_never_overwrites():
    payload = document()
    store = MockDatabase(documents={uuid4(): payload})
    with pytest.raises(versions().ContentAlreadyExists):
        store.create({**payload, "intro": "Duplicate"})
    assert store.get_by_slug("elon-musk") == payload


def test_mock_replace_requires_existing_document_and_current_version():
    payload = document()
    store = MockDatabase(documents={uuid4(): payload})
    etag = versions().document_etag(payload)
    changed = {**payload, "facts": [{"label": "New fact", "value": "Replacement"}]}
    result = store.replace("elon-musk", changed, etag)
    assert result == changed
    result["facts"][0]["value"] = "result mutation"
    changed["facts"][0]["value"] = "caller mutation"
    assert store.get_by_slug("elon-musk")["facts"][0]["value"] == "Replacement"
    with pytest.raises(versions().ContentPreconditionFailed):
        store.replace("elon-musk", payload, etag)
    with pytest.raises(versions().ContentNotFound):
        store.replace("missing", {**payload, "slug": "missing"}, etag)
    assert len(store.list_documents()) == 1


@pytest.mark.parametrize("operation", ["create", "replace"])
def test_mock_invalid_document_preserves_storage(operation):
    payload = document()
    store = MockDatabase(documents={uuid4(): payload})
    invalid = {**payload, "sections": []}
    with pytest.raises(ValidationError):
        if operation == "create":
            store.create(invalid)
        else:
            store.replace("elon-musk", invalid, versions().document_etag(payload))
    assert store.list_documents() == [payload]


def test_mock_replace_rejects_identity_change():
    payload = document()
    store = MockDatabase(documents={uuid4(): payload})
    with pytest.raises(ValueError):
        store.replace("elon-musk", {**payload, "slug": "someone-else"}, versions().document_etag(payload))
    assert store.list_documents() == [payload]


def test_mock_concurrent_replacements_allow_only_one_current_version():
    payload = document()
    store = MockDatabase(documents={uuid4(): payload})
    etag = versions().document_etag(payload)
    barrier = Barrier(2)

    def attempt(label):
        barrier.wait()
        try:
            store.replace("elon-musk", {**payload, "intro": label}, etag)
            return "saved"
        except versions().ContentPreconditionFailed:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(attempt, ["First edit", "Second edit"]))
    assert sorted(outcomes) == ["saved", "stale"]
    assert store.get_by_slug("elon-musk")["intro"] in {"First edit", "Second edit"}


class FakeSession:
    def __init__(self, *, inserted_id=None, row=None):
        self.inserted_id = inserted_id
        self.row = row
        self.calls = []
        self.transactions = 0
        self.transaction_active = False
        self.rollback_errors = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def begin(self):
        session = self

        class Transaction:
            def __enter__(self):
                session.transactions += 1
                session.transaction_active = True

            def __exit__(self, exc_type, *_):
                session.transaction_active = False
                if exc_type:
                    session.rollback_errors.append(exc_type)

        return Transaction()

    def scalar(self, statement):
        assert self.transaction_active
        self.calls.append(statement)
        return self.inserted_id

    def execute(self, statement):
        assert self.transaction_active
        self.calls.append(statement)
        session = self

        class Result:
            def first(self):
                return session.row

        return Result()


def test_postgres_create_is_atomic_insert_with_conflict_and_returning():
    payload = document()
    session = FakeSession(inserted_id=uuid4())
    store = PostgresDatabase(session_factory=lambda: session)
    result = store.create(payload)
    assert result == payload
    assert session.transactions == 1
    assert len(session.calls) == 1
    compiled = session.calls[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "INSERT INTO documents" in sql
    assert "ON CONFLICT (tenant_id, (data ->> 'kind'), (data ->> 'slug')) DO NOTHING" in sql
    assert "RETURNING documents.id" in sql
    assert payload in compiled.params.values()
    result["facts"][0]["value"] = "returned mutation"
    assert payload["facts"][0]["value"] == "June 28, 1971"


def test_postgres_create_duplicate_rolls_back():
    session = FakeSession()
    with pytest.raises(versions().ContentAlreadyExists):
        PostgresDatabase(session_factory=lambda: session).create(document())
    assert session.rollback_errors == [versions().ContentAlreadyExists]


def test_postgres_replace_locks_row_then_updates_same_id_in_transaction():
    payload = document()
    id = uuid4()
    session = FakeSession(row=(id, payload))
    changed = {**payload, "intro": "Updated full document"}
    result = PostgresDatabase(session_factory=lambda: session).replace(
        "elon-musk", changed, versions().document_etag(payload)
    )
    assert result == changed
    assert session.transactions == 1
    assert len(session.calls) == 2
    read = session.calls[0].compile(dialect=postgresql.dialect())
    update = session.calls[1].compile(dialect=postgresql.dialect())
    assert "SELECT documents.id, documents.data" in str(read)
    assert "FOR UPDATE" in str(read)
    assert "data ->> 'kind'" in str(read)
    assert "data ->> 'slug'" in str(read)
    assert "biography" in read.params.values()
    assert "elon-musk" in read.params.values()
    assert "UPDATE documents SET data=" in str(update)
    assert "WHERE documents.id =" in str(update)
    assert id in update.params.values()
    assert changed in update.params.values()
    result["facts"][0]["value"] = "returned mutation"
    assert changed["facts"][0]["value"] == "June 28, 1971"


@pytest.mark.parametrize("missing", [False, True])
def test_postgres_replace_rejects_missing_or_stale_without_update(missing):
    payload = document()
    session = FakeSession(row=None if missing else (uuid4(), payload))
    error = versions().ContentNotFound if missing else versions().ContentPreconditionFailed
    with pytest.raises(error):
        PostgresDatabase(session_factory=lambda: session).replace("elon-musk", payload, '"stale"')
    assert len(session.calls) == 1
    assert session.rollback_errors == [error]


def test_postgres_rejects_invalid_or_mismatched_document_before_opening_session():
    def forbidden_session():
        raise AssertionError("Invalid payload must not open a database session")

    store = PostgresDatabase(session_factory=forbidden_session)
    payload = document()
    with pytest.raises(ValidationError):
        store.create({**payload, "sections": []})
    with pytest.raises(ValidationError):
        store.replace("elon-musk", {**payload, "sections": []}, '"anything"')
    with pytest.raises(ValueError):
        store.replace("elon-musk", {**payload, "slug": "renamed"}, '"anything"')
