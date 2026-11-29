from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from pythoncontent.content_schema import validated_document
from pythoncontent.content_versions import ContentAlreadyExists, ContentNotFound, ContentPreconditionFailed, document_etag
from pythoncontent.database import MockDatabase, PostgresDatabase
from pythoncontent.mock_data import sample_documents
from pythoncontent.models import Document
from test_content_type_schema import typed_document
from test_edit_storage import FakeSession


def biography(slug='example'):
    return {**next(iter(sample_documents().values())), 'slug': slug}


def test_mock_same_slug_can_exist_for_each_kind_and_tenant():
    store = MockDatabase()
    for tenant in ('default', 'alpha', 'beta'):
        view = store.for_tenant(tenant)
        for data in (biography(), typed_document('article'), typed_document('product')):
            saved = view.create_content(data)
            assert saved == validated_document(data)
            assert view.get_content(data['kind'], 'example') == saved
            with pytest.raises(ContentAlreadyExists):
                view.create_content(data)
        assert {data['kind'] for data in view.list_content()} == {'biography', 'article', 'product'}
        assert len(view.list_content('article')) == 1
    views = [store.for_tenant(tenant) for tenant in ('default', 'alpha', 'beta')]
    assert len(set().union(*(view.documents for view in views))) == 9
    assert uuid5(NAMESPACE_URL, 'pythoncontent:biography:example') in store.documents
    assert uuid5(NAMESPACE_URL, 'pythoncontent:article:example') in store.documents
    assert uuid5(NAMESPACE_URL, 'pythoncontent:tenant:alpha:product:example') in views[1].documents
    assert store.for_tenant('empty').list_content() == []


def test_mock_initial_documents_use_kind_and_slug_for_duplicates():
    store = MockDatabase(documents={uuid4(): biography(), uuid4(): typed_document()})
    assert len(store.list_content()) == 2
    with pytest.raises(ValueError):
        MockDatabase(documents={uuid4(): typed_document(), uuid4(): typed_document()})


def test_mock_save_uses_kind_identity_and_preserves_existing_ids():
    biography_id, article_id = uuid4(), uuid4()
    store = MockDatabase(documents={biography_id: biography(), article_id: typed_document()})
    article = typed_document()
    store.save({**article, 'intro': 'Updated article'})
    store.save(typed_document('product'))
    assert store.documents[article_id]['intro'] == 'Updated article'
    assert store.documents[biography_id] == validated_document(biography())
    assert len(store.documents) == 3


def test_mock_legacy_reads_and_discovery_only_expose_biographies():
    store = MockDatabase(documents={uuid4(): typed_document(), uuid4(): typed_document('product'), uuid4(): biography()})
    assert store.get_by_slug('example')['kind'] == 'biography'
    assert [data['kind'] for data in store.list_documents()] == ['biography']
    assert store.browse().total == 1
    assert sum(item.count for item in store.category_counts()) == 1
    store.create_content(typed_document(slug='article-only'))
    assert store.get_by_slug('article-only') is None
    assert store.browse(query='Example content').total == 0


@pytest.mark.parametrize('kind', ['article', 'product'])
def test_mock_typed_reads_and_writes_copy_nested_payloads(kind):
    store = MockDatabase()
    payload = typed_document(kind)
    result = store.create_content(payload)
    payload['sections'][0]['paragraphs'][0] = 'Caller mutation'
    result['sections'][0]['paragraphs'][0] = 'Result mutation'
    read = store.get_content(kind, 'example')
    listed = store.list_content(kind)
    read['sections'][0]['paragraphs'][0] = 'Read mutation'
    listed[0]['sections'][0]['paragraphs'][0] = 'List mutation'
    assert store.get_content(kind, 'example')['sections'][0]['paragraphs'] == ['Description from the document.']


@pytest.mark.parametrize('kind', ['article', 'product'])
def test_mock_typed_replace_is_atomic_and_tenant_local(kind):
    root = MockDatabase()
    alpha, beta = root.for_tenant('alpha'), root.for_tenant('beta')
    payload = typed_document(kind)
    alpha.create_content(payload)
    beta.create_content(payload)
    alpha.create_content(biography())
    etag = document_etag(payload)
    barrier = Barrier(2)

    def attempt(label):
        barrier.wait()
        try:
            alpha.replace_content(kind, 'example', {**payload, 'intro': label}, etag)
            return 'saved'
        except ContentPreconditionFailed:
            return 'stale'

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(attempt, ['One', 'Two'])) == ['saved', 'stale']
    assert beta.get_content(kind, 'example') == validated_document(payload)
    assert alpha.get_by_slug('example') == validated_document(biography())
    with pytest.raises(ContentNotFound):
        root.replace_content(kind, 'example', payload, etag)


@pytest.mark.parametrize('backend', ['mock', 'postgres'])
@pytest.mark.parametrize('kind', ['article', 'product'])
def test_legacy_writes_reject_other_kinds_before_storage(backend, kind):
    def forbidden_session():
        raise AssertionError('Invalid identity must not open a session')
    store = MockDatabase() if backend == 'mock' else PostgresDatabase(forbidden_session)
    with pytest.raises(ValueError):
        store.create(typed_document(kind))
    with pytest.raises(ValueError):
        store.replace('example', typed_document(kind), 'etag')


@pytest.mark.parametrize('backend', ['mock', 'postgres'])
@pytest.mark.parametrize('bad_kind', ['unknown', '', 1, []])
def test_unknown_kind_calls_fail_before_sessions(backend, bad_kind):
    def forbidden_session():
        raise AssertionError('Unknown kind must not open a session')
    store = MockDatabase() if backend == 'mock' else PostgresDatabase(forbidden_session)
    for operation in (lambda: store.get_content(bad_kind, 'example'),
                      lambda: store.list_content(bad_kind),
                      lambda: store.replace_content(bad_kind, 'example', typed_document(), 'etag')):
        with pytest.raises(ValueError):
            operation()


@pytest.mark.parametrize('backend', ['mock', 'postgres'])
def test_none_is_only_allowed_as_an_unfiltered_list_kind(backend):
    def forbidden_session():
        raise AssertionError('Missing explicit kind must not open a session')
    store = MockDatabase() if backend == 'mock' else PostgresDatabase(forbidden_session)
    with pytest.raises(ValueError):
        store.get_content(None, 'example')
    with pytest.raises(ValueError):
        store.replace_content(None, 'example', typed_document(), 'etag')


@pytest.mark.parametrize('backend', ['mock', 'postgres'])
@pytest.mark.parametrize('patch', [{'slug': 'renamed'}, {'kind': 'product'}])
def test_typed_replace_rejects_identity_change_before_storage(backend, patch):
    def forbidden_session():
        raise AssertionError('Mismatched identity must not open a session')
    store = MockDatabase() if backend == 'mock' else PostgresDatabase(forbidden_session)
    data = typed_document('product') if patch.get('kind') == 'product' else {**typed_document(), **patch}
    with pytest.raises(ValueError):
        store.replace_content('article', 'example', data, 'etag')


class ReadingSession:
    def __init__(self, data):
        self.data, self.calls = data, []
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def scalar(self, statement):
        self.calls.append(statement)
        return self.data
    def scalars(self, statement):
        self.calls.append(statement)
        return [self.data]


@pytest.mark.parametrize('kind', ['article', 'product'])
@pytest.mark.parametrize('operation', ['get', 'list', 'create', 'save', 'replace'])
def test_postgres_typed_operations_use_tenant_and_kind_without_joins(kind, operation):
    data = typed_document(kind)
    session = ReadingSession(data) if operation in {'get', 'list'} else FakeSession(inserted_id=uuid4(), row=(uuid4(), data))
    store = PostgresDatabase(lambda: session, tenant_id='alpha')
    if operation == 'get': result = store.get_content(kind, 'example')
    elif operation == 'list': result = store.list_content(kind)[0]
    elif operation == 'create': result = store.create_content(data)
    elif operation == 'save':
        store.save(data)
        result = validated_document(data)
    else: result = store.replace_content(kind, 'example', data, document_etag(data))
    assert result == validated_document(data)
    assert len(session.calls) == (2 if operation == 'replace' else 1)
    for statement in session.calls:
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        assert 'alpha' in compiled.params.values()
        assert ' JOIN ' not in sql.upper()
        if statement.is_insert:
            assert "ON CONFLICT (tenant_id, (data ->> 'kind'), (data ->> 'slug'))" in sql
            assert validated_document(data) in compiled.params.values()
        else:
            assert 'documents.tenant_id =' in sql
            assert "data ->> 'kind'" in sql
            assert kind in compiled.params.values()
            if operation in {'get', 'replace'}:
                assert "data ->> 'slug'" in sql
                assert 'example' in compiled.params.values()
    if operation == 'replace':
        assert 'FOR UPDATE' in str(session.calls[0].compile(dialect=postgresql.dialect()))
        assert session.transactions == 1


def test_postgres_unfiltered_list_is_tenant_local_and_missing_get_returns_none():
    session = ReadingSession(None)
    store = PostgresDatabase(lambda: session, tenant_id='alpha')
    assert store.get_content('article', 'missing') is None
    session.data = typed_document('product')
    assert store.list_content()[0]['kind'] == 'product'
    compiled = session.calls[-1].compile(dialect=postgresql.dialect())
    assert 'alpha' in compiled.params.values()
    assert "data ->> 'kind'" not in str(compiled)


@pytest.mark.parametrize('missing', [False, True])
def test_postgres_typed_replace_rolls_back_missing_or_stale_without_update(missing):
    data = typed_document()
    session = FakeSession(row=None if missing else (uuid4(), data))
    error = ContentNotFound if missing else ContentPreconditionFailed
    with pytest.raises(error):
        PostgresDatabase(lambda: session).replace_content('article', 'example', data, 'stale')
    assert len(session.calls) == 1
    assert session.rollback_errors == [error]


def test_model_and_unapplied_migration_allow_typed_identity_without_changing_index():
    table = str(CreateTable(Document.__table__).compile(dialect=postgresql.dialect()))
    assert "data->>'kind' IN ('biography', 'article', 'product')" in table
    index = next(index for index in Document.__table__.indexes if index.unique)
    assert index.name == 'uq_documents_tenant_kind_slug'
    assert "(tenant_id, (data ->> 'kind'), (data ->> 'slug'))" in str(CreateIndex(index).compile(dialect=postgresql.dialect()))
    migration = Path('docs/pythoncontent/migrations/002_content_types.sql').read_text()
    assert 'UNAPPLIED' in migration
    assert 'DROP CONSTRAINT ck_documents_identity' in migration
    assert 'ADD CONSTRAINT ck_documents_identity' in migration
    assert "data->>'kind' IN ('biography', 'article', 'product')" in migration
    assert "data->>'schema_version' = '1'" in migration
    assert "^[a-z0-9]+(-[a-z0-9]+)*$" in migration
    assert migration.strip().endswith('COMMIT;')
    assert 'DROP INDEX' not in migration and 'CREATE TABLE' not in migration
