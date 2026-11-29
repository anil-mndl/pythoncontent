from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from pythoncontent.content_versions import ContentNotFound, ContentPreconditionFailed, document_etag
from pythoncontent.database import MockDatabase, PostgresDatabase
from pythoncontent.mock_data import sample_documents, sample_type_documents
from test_edit_storage import FakeSession


def payloads():
    return {**sample_documents(), **sample_type_documents()}


def compile_sql(statement):
    return statement.compile(dialect=postgresql.dialect())


def test_mock_ping_and_tenant_kind_scoped_conditional_delete():
    root = MockDatabase(documents=payloads())
    assert root.ping() is True
    data = root.list_content('article')[0]
    other = root.for_tenant('other')
    other.save(data)
    with pytest.raises(ContentPreconditionFailed):
        root.delete_content('article', data['slug'], 'stale')
    assert root.get_content('article', data['slug']) == data
    root.delete_content('article', data['slug'], document_etag(data))
    assert root.get_content('article', data['slug']) is None
    assert other.get_content('article', data['slug']) == data
    with pytest.raises(ContentNotFound):
        root.delete_content('article', data['slug'], document_etag(data))


def test_mock_concurrent_delete_and_replace_are_serialized():
    store = MockDatabase(documents=sample_type_documents())
    data = store.list_content('article')[0]
    barrier = Barrier(2)

    def attempt(operation):
        barrier.wait()
        try:
            if operation == 'delete':
                store.delete_content('article', data['slug'], document_etag(data))
            else:
                store.replace_content('article', data['slug'], {**data, 'summary': 'updated'}, document_etag(data))
            return 'success'
        except (ContentNotFound, ContentPreconditionFailed):
            return 'rejected'

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, ['delete', 'replace'])) == ['rejected', 'success']


def test_postgres_delete_locks_and_deletes_exact_tenant_identity_in_one_transaction():
    data = next(iter(sample_type_documents().values()))
    session = FakeSession(row=(uuid4(), data))
    PostgresDatabase(lambda: session, tenant_id='alpha').delete_content(data['kind'], data['slug'], document_etag(data))
    assert session.transactions == 1
    assert len(session.calls) == 2
    read, deletion = map(compile_sql, session.calls)
    assert 'FOR UPDATE' in str(read)
    assert str(deletion).startswith('DELETE FROM documents')
    for statement in (read, deletion):
        assert 'documents.tenant_id =' in str(statement)
        assert "data ->> 'kind'" in str(statement)
        assert "data ->> 'slug'" in str(statement)
        assert {'alpha', data['kind'], data['slug']} <= set(statement.params.values())


@pytest.mark.parametrize('missing', [False, True])
def test_postgres_delete_rejects_missing_or_stale_without_deleting(missing):
    data = next(iter(sample_type_documents().values()))
    session = FakeSession(row=None if missing else (uuid4(), data))
    error = ContentNotFound if missing else ContentPreconditionFailed
    with pytest.raises(error):
        PostgresDatabase(lambda: session).delete_content(data['kind'], data['slug'], 'stale')
    assert len(session.calls) == 1
    assert session.rollback_errors == [error]


def test_mock_summaries_project_filter_search_literal_and_stably_paginate():
    store = MockDatabase(documents=payloads())
    data = store.list_content('article')[0]
    store.save({**data, 'slug': 'alpha', 'title': 'A 100%_literal title'})
    store.save({**data, 'slug': 'beta', 'title': 'a 100%_literal title'})
    store.for_tenant('elsewhere').save({**data, 'slug': 'gamma', 'title': 'A 100%_literal title'})
    page = store.list_content_summaries(query='100%_literal', page_size=1, page=2)
    assert page == {'items': [{'kind': 'article', 'slug': 'beta', 'title': 'a 100%_literal title',
                               'category': data['category'], 'summary': data['summary']}],
                    'total': 2, 'page': 2, 'pages': 2}
    page['items'][0]['title'] = 'mutated'
    assert store.get_content('article', 'beta')['title'] == 'a 100%_literal title'
    assert store.list_content_summaries(kind='product')['total'] == 1
    biography = store.list_content_summaries(kind='biography')['items'][0]
    assert biography['title'] == store.get_by_slug(biography['slug'])['name']
    assert store.list_content_summaries(query='absent') == {'items': [], 'total': 0, 'page': 1, 'pages': 0}


@pytest.mark.parametrize('backend', ['mock', 'postgres'])
@pytest.mark.parametrize('options', [{'page': 0}, {'page': True}, {'page': 1.5}, {'page_size': 0}, {'page_size': 101}, {'page_size': False}, {'kind': 'bad'}])
def test_summary_validation_precedes_database_access(backend, options):
    def forbidden():
        raise AssertionError('Invalid summaries must not open a session')
    store = MockDatabase() if backend == 'mock' else PostgresDatabase(forbidden)
    with pytest.raises(ValueError):
        store.list_content_summaries(**options)


class ReadSession:
    def __init__(self, scalar_result=None, values=()):
        self.scalar_result, self.values, self.calls = scalar_result, values, []
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def scalar(self, statement):
        self.calls.append(statement)
        return self.scalar_result
    def scalars(self, statement):
        self.calls.append(statement)
        return self.values


def test_postgres_summaries_count_project_and_paginate_in_sql():
    session = ReadSession(scalar_result=8, values=[{'kind': 'article', 'slug': 'one', 'title': 'One', 'category': 'News', 'summary': 'Text'}])
    result = PostgresDatabase(lambda: session, tenant_id='alpha').list_content_summaries(kind='article', query='100%_', page=3, page_size=2)
    assert result['total'] == 8 and result['page'] == 3 and result['pages'] == 4
    assert len(session.calls) == 2
    count, projection = map(compile_sql, session.calls)
    assert 'count(' in str(count)
    sql = str(projection)
    assert 'jsonb_build_object' in sql
    assert 'SELECT documents.data ' not in sql
    assert 'LIMIT' in sql and 'OFFSET' in sql and 'ORDER BY' in sql
    assert 'coalesce' in sql
    assert 4 in projection.params.values() and 2 in projection.params.values()
    assert '100/%/_' in projection.params.values()
    for statement in (count, projection):
        assert {'alpha', 'article'} <= set(statement.params.values())


def test_postgres_ping_uses_one_select():
    session = ReadSession(scalar_result=1)
    assert PostgresDatabase(lambda: session).ping() is True
    assert str(session.calls[0]) == 'SELECT 1'


def test_mock_aliases_are_tenant_scoped_shared_between_views_and_copied():
    store = MockDatabase()
    alpha = store.for_tenant('alpha')
    alpha.save_alias('/biography/Élon_Musk', 'biography', 'elon-musk')
    view = store.for_tenant('alpha')
    assert view.get_alias('/biography/Élon_Musk') == {'kind': 'biography', 'slug': 'elon-musk'}
    assert store.get_alias('/biography/Élon_Musk') is None
    alias = view.get_alias('/biography/Élon_Musk')
    alias['slug'] = 'changed'
    assert alpha.get_alias('/biography/Élon_Musk')['slug'] == 'elon-musk'


@pytest.mark.parametrize('path', ['', 'relative', '//external/path', 'https://example.com/a', '/bad\npath', '/' + 'a' * 2048])
def test_aliases_reject_unsafe_paths(path):
    store = MockDatabase()
    with pytest.raises(ValueError):
        store.save_alias(path, 'biography', 'elon-musk')


def test_postgres_alias_lookup_is_one_tenant_scoped_projected_query():
    session = ReadSession(scalar_result={'kind': 'article', 'slug': 'one'})
    result = PostgresDatabase(lambda: session, tenant_id='alpha').get_alias('/old/One')
    assert result == {'kind': 'article', 'slug': 'one'}
    compiled = compile_sql(session.calls[0])
    assert 'content_aliases' in str(compiled)
    assert {'alpha', '/old/One'} <= set(compiled.params.values())
    from pythoncontent.models import ContentAlias
    table = str(CreateTable(ContentAlias.__table__).compile(dialect=postgresql.dialect()))
    assert 'PRIMARY KEY (tenant_id, path)' in table
    assert "kind IN ('biography', 'article', 'product')" in table


def pg_environment(**overrides):
    return {'PGSQL_DB': 'content', 'PGSQL_USER': 'remote-user', 'PGSQL_PASSWORD': 'p@ss:/secret',
            'PGSQL_HOST': 'db.example.com', 'PGSQL_PORT': '25060', **overrides}


def test_runtime_explicit_mock_is_isolated_seeded_and_ignores_database_credentials():
    from pythoncontent.runtime import create_runtime
    runtime = create_runtime(pg_environment(PYTHONCONTENT_DATABASE_BACKEND='mock'))
    assert runtime.engine is None
    assert runtime.repository.backend == 'mock'
    assert len(runtime.repository.list_content()) == 9
    assert len(runtime.repository.list_documents()) == 7
    assert 'p@ss' not in repr(runtime)
    assert create_runtime({}).repository.backend == 'mock'


def test_runtime_remote_pgsql_overrides_stale_url_preserves_password_and_requires_tls():
    from pythoncontent.runtime import get_database_url
    url = get_database_url(pg_environment(PYTHONCONTENT_DATABASE_URL='postgresql://local:local@localhost/old'))
    assert url.drivername == 'postgresql+psycopg'
    assert url.host == 'db.example.com' and url.port == 25060
    assert url.database == 'content' and url.username == 'remote-user'
    assert url.password == 'p@ss:/secret' and url.query['sslmode'] == 'require'
    assert 'p@ss' not in repr(url) and 'secret' not in str(url)
    assert get_database_url(pg_environment(PGSQL_HOST='localhost')).query['sslmode'] == 'prefer'
    assert get_database_url(pg_environment(PGSQL_SSLMODE='verify-full')).query['sslmode'] == 'verify-full'


@pytest.mark.parametrize('environment', [
    {'PGSQL_PASSWORD': 'do-not-show', 'PYTHONCONTENT_DATABASE_URL': 'postgresql://local:local@localhost/old'},
    {'PYTHONCONTENT_DATABASE_BACKEND': 'postgres'},
    {'PYTHONCONTENT_DATABASE_BACKEND': 'unknown'},
    pg_environment(PGSQL_PORT='do-not-show'),
    {'PYTHONCONTENT_DATABASE_URL': 'sqlite:///do-not-show'},
    {'PYTHONCONTENT_DATABASE_URL': 'not-a-valid-do-not-show-url'},
])
def test_runtime_invalid_configuration_fails_without_exposing_credentials(environment):
    from pythoncontent.runtime import create_runtime
    with pytest.raises(ValueError) as error:
        create_runtime(environment)
    assert 'do-not-show' not in str(error.value)


def test_runtime_url_tls_and_lazy_bounded_engine(monkeypatch):
    from pythoncontent import runtime
    calls = []
    engine = object()
    monkeypatch.setattr(runtime, 'create_engine', lambda url, **options: calls.append((url, options)) or engine)
    result = runtime.create_runtime({'PYTHONCONTENT_DATABASE_URL': 'postgresql://user:secret@db.example.com/content?sslmode=verify-full'})
    assert result.engine is engine and result.repository.backend == 'postgres'
    url, options = calls[0]
    assert url.drivername == 'postgresql+psycopg' and url.query['sslmode'] == 'verify-full'
    assert options['pool_pre_ping'] is True
    assert options['pool_size'] == 5 and options['max_overflow'] == 5
    assert options['connect_args'] == {'connect_timeout': 10, 'application_name': 'pythoncontent'}
    assert 'secret' not in repr(result)


def test_initialize_schema_registers_agent_keys_in_a_fresh_process():
    import subprocess
    import sys
    import textwrap

    result = subprocess.run(
        [sys.executable, '-c', textwrap.dedent('''
            import sys
            from sqlalchemy import create_mock_engine
            from pythoncontent.runtime import initialize_schema

            assert 'pythoncontent.main' not in sys.modules
            assert 'pythoncontent.agent_keys' not in sys.modules
            statements = []
            engine = create_mock_engine(
                'postgresql+psycopg://',
                lambda statement, *args, **kwargs: statements.append(
                    str(statement.compile(dialect=engine.dialect))
                ),
            )
            initialize_schema(engine)
            assert 'pythoncontent.main' not in sys.modules
            schema = '\\n'.join(statements)
            for table in ('content', 'version', 'attribute', 'attributekey', 'image', 'tag', 'content_tag', 'agent_api_keys'):
                assert f'CREATE TABLE {table} ' in schema, f'Missing table: {table}'
            assert 'CREATE TABLE documents ' not in schema
            assert 'CREATE TABLE content_aliases ' not in schema
        ''')],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_runtime_uses_selected_biography_table_and_prefix(monkeypatch):
    from pythoncontent import runtime
    monkeypatch.setattr(runtime, 'create_engine', lambda *_args, **_kwargs: object())
    result = runtime.create_runtime(pg_environment(PYTHONCONTENT_DB_TABLE_PREFIX='biog_legacy__'))
    assert type(result.repository).__name__ == 'LegacyPostgresDatabase'
    assert result.repository.table_prefix == 'biog_legacy__'


@pytest.mark.parametrize('prefix', ['bad-name', 'schema.', 'x;drop', '9start', 'x' * 51])
def test_runtime_rejects_invalid_table_prefix_before_creating_pool(monkeypatch, prefix):
    from pythoncontent import runtime
    calls = []
    monkeypatch.setattr(runtime, 'create_engine', lambda *_args, **_kwargs: calls.append(True))
    with pytest.raises(ValueError, match='prefix'):
        runtime.create_runtime(pg_environment(PYTHONCONTENT_DB_TABLE_PREFIX=prefix))
    assert calls == []


def test_initialize_schema_creates_selected_relational_tables_and_unprefixed_keys():
    from sqlalchemy import create_mock_engine
    from pythoncontent.runtime import initialize_schema
    statements = []
    engine = create_mock_engine('postgresql+psycopg://', lambda statement, *args, **kwargs:
                               statements.append(str(statement.compile(dialect=engine.dialect))))
    initialize_schema(engine, table_prefix='biog_legacy__')
    schema = '\n'.join(statements)
    for table in ('content', 'version', 'attribute', 'attributekey', 'image', 'tag', 'content_tag'):
        assert f'CREATE TABLE biog_legacy__{table} ' in schema
    assert 'CREATE TABLE agent_api_keys ' in schema
    assert 'CREATE TABLE documents ' not in schema
    assert 'CREATE TABLE content_aliases ' not in schema
    assert 'CREATE TABLE content_items ' not in schema
    assert 'CREATE TABLE admin_users ' not in schema
    assert 'FOREIGN KEY(content_id) REFERENCES biog_legacy__content (id)' in schema
    assert '"seoUrl" VARCHAR(255) NOT NULL' in schema


def test_original_schema_accepts_long_valid_prefix_without_overlong_indexes():
    from sqlalchemy import create_mock_engine
    from pythoncontent.runtime import initialize_schema
    statements = []
    engine = create_mock_engine('postgresql+psycopg://', lambda statement, *args, **kwargs:
                               statements.append(str(statement.compile(dialect=engine.dialect))))
    initialize_schema(engine, table_prefix='x' * 50)
    assert len(statements) >= 2
