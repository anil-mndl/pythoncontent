from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from pythoncontent.content_versions import ContentAlreadyExists, ContentNotFound, ContentPreconditionFailed, document_etag
from pythoncontent.database import MockDatabase, PostgresDatabase
from pythoncontent.mock_data import sample_documents
from pythoncontent.models import Document


def document():
    return next(data for data in sample_documents().values() if data["slug"] == "elon-musk")


def test_mock_tenant_views_share_storage_and_lock_but_begin_empty():
    root = MockDatabase(documents=sample_documents())
    alpha = root.for_tenant("alpha")
    alpha_again = root.for_tenant("alpha")
    beta = alpha.for_tenant("beta")
    assert alpha.documents is alpha_again.documents
    assert alpha.documents is not beta.documents
    assert alpha._lock is alpha_again._lock is beta._lock is root._lock
    assert alpha.tenant_id == "alpha"
    assert alpha.list_documents() == []
    assert beta.get_by_slug("elon-musk") is None
    assert alpha.browse().total == 0
    assert alpha.category_counts() == []
    assert len(alpha.for_tenant("default").list_documents()) == 7


def test_mock_binding_current_tenant_preserves_repository_identity():
    root = MockDatabase(documents=sample_documents())
    assert root.for_tenant("default") is root
    alpha = root.for_tenant("alpha")
    assert alpha.for_tenant("alpha") is alpha


def test_mock_create_and_save_duplicate_slugs_are_tenant_local():
    root = MockDatabase()
    alpha, beta = root.for_tenant("alpha"), root.for_tenant("beta")
    payload = document()
    alpha.create(payload)
    beta.create({**payload, "intro": "Beta content"})
    assert set(alpha.documents).isdisjoint(beta.documents)
    with pytest.raises(ContentAlreadyExists):
        alpha.for_tenant("alpha").create(payload)
    alpha.save({**payload, "intro": "Alpha saved"})
    assert alpha.for_tenant("alpha").get_by_slug(payload["slug"])["intro"] == "Alpha saved"
    assert beta.get_by_slug(payload["slug"])["intro"] == "Beta content"
    assert root.documents == {}
    gamma = alpha.for_tenant("gamma")
    gamma.save(payload)
    assert gamma.get_by_slug(payload["slug"]) == payload


def test_mock_replace_etag_missing_and_stale_checks_are_tenant_local():
    root = MockDatabase(documents=sample_documents())
    alpha, beta = root.for_tenant("alpha"), root.for_tenant("beta")
    payload = document()
    etag = document_etag(payload)
    with pytest.raises(ContentNotFound):
        alpha.replace(payload["slug"], payload, etag)
    alpha.create(payload)
    beta.create({**payload, "intro": "Beta content"})
    changed = {**payload, "intro": "Alpha replacement"}
    assert alpha.replace(payload["slug"], changed, etag) == changed
    with pytest.raises(ContentPreconditionFailed):
        alpha.for_tenant("alpha").replace(payload["slug"], payload, etag)
    with pytest.raises(ContentPreconditionFailed):
        beta.replace(payload["slug"], changed, etag)
    assert beta.get_by_slug(payload["slug"])["intro"] == "Beta content"
    assert root.get_by_slug(payload["slug"]) == payload


def test_mock_reads_catalog_and_mutations_remain_isolated():
    root = MockDatabase(documents=sample_documents())
    alpha, beta = root.for_tenant("alpha"), root.for_tenant("beta")
    payload = document()
    returned = alpha.create(payload)
    payload["facts"][0]["value"] = "Caller mutation"
    returned["facts"][0]["value"] = "Result mutation"
    read = alpha.for_tenant("alpha").list_documents()[0]
    read["facts"][0]["value"] = "Read mutation"
    beta.create({**document(), "category": "Tenant beta", "name": "Beta author"})
    assert alpha.get_by_slug("elon-musk")["facts"][0]["value"] == "June 28, 1971"
    assert [(item.name, item.count) for item in alpha.category_counts()] == [("Business", 1)]
    assert [(item.name, item.count) for item in beta.category_counts()] == [("Tenant beta", 1)]
    assert alpha.browse(query="Beta author").total == 0
    assert beta.browse(category="Business").total == 0
    assert alpha.browse().total == beta.browse().total == 1
    card = alpha.browse().items[0]
    card["cover"]["text"] = "Changed card"
    assert alpha.get_by_slug("elon-musk")["cover"] == document()["cover"]


def test_mock_concurrent_replacements_through_distinct_views_are_atomic():
    root = MockDatabase()
    root.for_tenant("alpha").create(document())
    barrier = Barrier(2)
    etag = document_etag(document())

    def attempt(label):
        view = root.for_tenant("alpha")
        barrier.wait()
        try:
            view.replace("elon-musk", {**document(), "intro": label}, etag)
            return "saved"
        except ContentPreconditionFailed:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(attempt, ["One", "Two"])) == ["saved", "stale"]


@pytest.mark.parametrize("tenant_id", ["", "Alpha", "1alpha", "a.b", "a b", "a/b", "a" * 64, "alpha\n", None, 1])
def test_repositories_reject_invalid_tenant_ids_before_sessions(tenant_id):
    def forbidden_session():
        raise AssertionError("Tenant validation must not open a session")

    with pytest.raises(ValueError):
        MockDatabase(tenant_id=tenant_id)
    with pytest.raises(ValueError):
        PostgresDatabase(forbidden_session, tenant_id=tenant_id)
    with pytest.raises(ValueError):
        MockDatabase().for_tenant(tenant_id)
    with pytest.raises(ValueError):
        PostgresDatabase(forbidden_session).for_tenant(tenant_id)


@pytest.mark.parametrize("tenant_id", ["a", "alpha", "team_2", "site-3", "a" * 63])
def test_repository_scopes_accept_stable_tenant_ids(tenant_id):
    assert MockDatabase().for_tenant(tenant_id).tenant_id == tenant_id
    factory = lambda: None
    store = PostgresDatabase(factory)
    view = store.for_tenant(tenant_id)
    assert store.tenant_id == "default"
    assert view.tenant_id == tenant_id
    assert view.session_factory is factory


class RecordingSession:
    def __init__(self):
        self.calls = []
        self.row = (uuid4(), document())

    def __enter__(self): return self
    def __exit__(self, *_): pass
    def begin(self): return self

    def scalar(self, statement):
        self.calls.append(statement)
        if statement.is_select:
            return 1 if "count(" in str(statement) else document()
        return self.row[0]

    def scalars(self, statement):
        self.calls.append(statement)
        return [document()]

    def execute(self, statement):
        self.calls.append(statement)
        session = self

        class Result:
            def first(self): return session.row
            def __iter__(self): return iter([("Business", 1)])

        return Result()


@pytest.mark.parametrize("operation", ["get", "list", "counts", "browse", "save", "create", "replace"])
def test_every_postgres_operation_scopes_its_sql_without_new_factories(operation):
    session = RecordingSession()
    factory = lambda: session
    store = PostgresDatabase(factory).for_tenant("alpha")
    assert store.session_factory is factory
    if operation == "get": store.get_by_slug("elon-musk")
    elif operation == "list": store.list_documents()
    elif operation == "counts": store.category_counts()
    elif operation == "browse": store.browse(query="Physics", category="Business", page=2)
    elif operation == "save": store.save(document())
    elif operation == "create": store.create(document())
    else: store.replace("elon-musk", document(), document_etag(document()))
    assert len(session.calls) == (2 if operation in {"browse", "replace"} else 1)
    for statement in session.calls:
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        assert "alpha" in compiled.params.values()
        if sql.startswith("INSERT"):
            assert "(id, tenant_id, data)" in sql
            assert "ON CONFLICT (tenant_id, (data ->> 'kind'), (data ->> 'slug'))" in sql
            assert "data_1" not in compiled.params
        else:
            assert "documents.tenant_id =" in sql.split("WHERE", 1)[1]


def test_schema_and_migration_make_document_identity_tenant_local():
    dialect = postgresql.dialect()
    table = str(CreateTable(Document.__table__).compile(dialect=dialect))
    assert "tenant_id VARCHAR(63) DEFAULT 'default' NOT NULL" in table
    assert "ck_documents_tenant_id" in table
    assert "^[a-z][a-z0-9_-]{0,62}$" in table
    assert Document.__table__.c.tenant_id.default.arg == "default"
    index = next(index for index in Document.__table__.indexes if index.unique)
    assert index.name == "uq_documents_tenant_kind_slug"
    ddl = str(CreateIndex(index).compile(dialect=dialect))
    assert "(tenant_id, (data ->> 'kind'), (data ->> 'slug'))" in ddl
    migration = Path("docs/pythoncontent/migrations/001_tenant_documents.sql").read_text()
    assert migration.strip().startswith("BEGIN;")
    assert migration.strip().endswith("COMMIT;")
    assert "UPDATE documents SET tenant_id = 'default' WHERE tenant_id IS NULL" in migration
    assert "DROP INDEX" in migration and "uq_documents_kind_slug" in migration
    assert "uq_documents_tenant_kind_slug" in migration
    assert "ck_documents_tenant_id" in migration
    assert "^[a-z][a-z0-9_-]{0,62}$" in migration
