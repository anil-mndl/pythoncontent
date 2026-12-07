"""Native editorial metadata uses the existing public snapshot and fresh views."""

from contextlib import nullcontext
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, Table, create_engine, delete, insert, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from pythoncontent.content_versions import document_etag
from pythoncontent.legacy_database import LegacyPostgresDatabase
from pythoncontent.main import create_app
from pythoncontent.public_catalog import PublicCatalog
from test_legacy_database import source

TODAY = date(2026, 12, 4)
OLD = datetime(2020, 1, 1)


@pytest.fixture
def native_source(source):
    engine, factory, tables = source
    with engine.begin() as connection:
        for column in ('hits', 'locked', 'noIndex'):
            connection.exec_driver_sql(f'ALTER TABLE content ADD COLUMN "{column}" INTEGER')
    # Keep optional native columns local to this fixture, preserving the shared source.
    tables = dict(tables, content=Table('content', MetaData(), autoload_with=engine))
    with engine.begin() as connection:
        connection.execute(update(tables['content']).values(hits=50, locked=0, noIndex=0))
    return engine, factory, tables


def add_page(connection, tables, identifier, *, kind='biography', slug=None, hits=50,
             body='<p>Public approved body.</p>', status=1, created=OLD, **fields):
    native = dict(
        id=identifier, seoUrl=slug or f'page-{identifier}', title=f'Page {identifier}',
        type=kind, published=1, version_id=identifier, hits=hits)
    connection.execute(insert(tables['content']), dict(native, **fields))
    connection.execute(insert(tables['version']), dict(
        id=identifier, content_id=identifier, status=status, summary='Summary fallback',
        detail=body, created=created))


def candidates(repository, **options):
    return repository.editorial_queue().candidates(today=TODAY, **options)


def test_native_hits_rank_public_approved_biographies_and_articles(native_source):
    engine, factory, tables = native_source
    with engine.begin() as connection:
        add_page(connection, tables, 2, kind='static', hits=200)
        add_page(connection, tables, 3, hits=100)
        add_page(connection, tables, 4, kind='product', hits=900)
        add_page(connection, tables, 5, hits=800, published=0)
        add_page(connection, tables, 6, hits=0)
        add_page(connection, tables, 7, hits=None)
        # The currently selected draft must not replace the older approved body.
        connection.execute(insert(tables['version']), dict(id=20, content_id=1, status=0,
            summary='Private draft', detail='<p>Draft.</p>', created=datetime(2026, 12, 3)))
        connection.execute(update(tables['content']).where(tables['content'].c.id == 1).values(version_id=20,
            lastModified=date(2020, 1, 1)))
    repo = LegacyPostgresDatabase(factory)
    result = candidates(repo, limit=2, origin='https://example.test')
    assert result['popularity_available'] is True and result['popularity_basis'] == 'legacy_hits'
    assert result['eligible_total'] == 3 and result['count'] == 2
    assert [(row['kind'], row['slug'], row['historical_hits']) for row in result['results']] == [
        ('article', 'page-2', 200), ('biography', 'page-3', 100)]
    assert result['results'][0]['url'] == 'https://example.test/article/page-2'
    old = candidates(repo, kind='biography', slug='old-person')['results'][0]
    assert old['updated_at'] == '2020-01-01'
    assert 'Draft' not in str(result) and 'Public approved body' not in str(result)


def test_native_queue_rejects_summary_placeholders_hidden_bodies_and_unapproved_versions(native_source):
    engine, factory, tables = native_source
    with engine.begin() as connection:
        for identifier, body, status in [(2, '', 1), (3, '<script>hidden</script>', 1),
                (4, '<p>Draft only.</p>', 0), (5, '<iframe>Hidden</iframe>', 1),
                (6, '<svg>Hidden</svg>', 1), (7, '<form>Hidden</form>', 1)]:
            add_page(connection, tables, identifier, body=body, status=status)
    repo = LegacyPostgresDatabase(factory)
    result = candidates(repo)
    assert [row['slug'] for row in result['results']] == ['old-person']
    # These are displayable fallback documents but not editorially eligible pages.
    assert len(repo.list_content()) == 7


def test_native_dates_use_projected_update_and_latest_approved_version(native_source):
    engine, factory, tables = native_source
    with engine.begin() as connection:
        add_page(connection, tables, 2, created=None)
        add_page(connection, tables, 3, created=datetime(2026, 12, 1), lastModified=date(2000, 1, 1))
        add_page(connection, tables, 4, created=OLD, lastModified=date(2026, 12, 1))
        add_page(connection, tables, 5, created=OLD, lastModified=date(2000, 1, 1))
        connection.execute(insert(tables['version']), dict(id=50, content_id=5, status=1,
            detail='<p>Fresh approval.</p>', created=datetime(2026, 12, 1)))
    repo = LegacyPostgresDatabase(factory)
    result = candidates(repo)
    assert result['unknown_date_count'] == 1
    assert [row['slug'] for row in result['results']] == ['old-person']


def test_native_locks_and_noindex_exclude_otherwise_eligible_pages(native_source):
    engine, factory, tables = native_source
    with engine.begin() as connection:
        add_page(connection, tables, 2, locked=1)
        add_page(connection, tables, 3, noIndex=1)
        add_page(connection, tables, 4, locked=0, noIndex=0)
    result = candidates(LegacyPostgresDatabase(factory))
    assert [row['slug'] for row in result['results']] == ['old-person', 'page-4']


def test_absent_hits_column_reports_popularity_unavailable(source):
    _, factory, _ = source
    result = candidates(LegacyPostgresDatabase(factory))
    assert result['popularity_available'] is False and result['popularity_basis'] is None
    assert result['results'] == []


@pytest.mark.parametrize('empty', [False, True])
def test_hits_column_capability_survives_zero_counts_and_empty_catalog(native_source, empty):
    engine, factory, tables = native_source
    with engine.begin() as connection:
        connection.execute(delete(tables['content']) if empty else update(tables['content']).values(hits=0))
    result = candidates(LegacyPostgresDatabase(factory))
    assert result['popularity_available'] is True and result['popularity_basis'] == 'legacy_hits'
    assert result['eligible_total'] == result['unknown_date_count'] == 0
    assert result['results'] == []


def test_public_catalog_defaults_to_explicitly_unavailable_queue():
    result = PublicCatalog(([], [])).editorial_queue().candidates(today=TODAY)
    assert result['popularity_available'] is False and result['results'] == []


@pytest.mark.parametrize('empty', [False, True])
def test_unreflected_source_adapter_defaults_to_unavailable_popularity(empty):
    rows = {name: [] for name in ('content', 'version', 'attribute', 'attributekey',
                                 'image', 'tag', 'content_tag')}
    if not empty:
        rows['content'] = [dict(id=1, type='biography', seoUrl='source-person', title='Source Person',
                                published=1, version_id=1, hits=50)]
        rows['version'] = [dict(id=1, content_id=1, status=1, created=OLD,
                                detail='<p>Approved public body.</p>')]

    class SourceRepository(LegacyPostgresDatabase):
        def _read(self, session):
            return rows

        def _reflect(self, session):
            pytest.fail('Source adapters must not reflect tables to guess popularity capability')

    repo = SourceRepository(nullcontext)
    try:
        view = repo.for_public_request()
        result = candidates(view)
        assert result['popularity_available'] is False and result['popularity_basis'] is None
        assert result['results'] == []
        assert (view.get_by_slug('source-person') is not None) is (not empty)
    finally:
        repo.close_public_cache()


def test_public_editorial_queries_share_one_snapshot_without_copying_corpus(native_source, monkeypatch):
    _, factory, _ = native_source
    reads = []
    read = LegacyPostgresDatabase._read
    def counted(self, session):
        reads.append(True)
        return read(self, session)
    monkeypatch.setattr(LegacyPostgresDatabase, '_read', counted)
    def forbidden(*args, **kwargs):
        pytest.fail('Editorial queries must not copy the document corpus')
    monkeypatch.setattr(PublicCatalog, 'list_content', forbidden)
    repo = LegacyPostgresDatabase(factory)
    try:
        for options in [{}, {'limit': 1}, {'kind': 'biography', 'slug': 'old-person'}]:
            assert candidates(repo.for_public_request(), **options)['count'] == 1
        assert len(reads) == 1
        assert candidates(repo.for_request())['count'] == 1
        assert len(reads) == 1
    finally:
        repo.close_public_cache()


@pytest.mark.parametrize('change', ['locked', 'noIndex', 'unpublished', 'body_removed', 'approved_recently'])
def test_fresh_native_queue_sees_external_changes_while_public_snapshot_is_warm(native_source, change):
    engine, factory, tables = native_source
    repo = LegacyPostgresDatabase(factory)
    try:
        assert candidates(repo.for_public_request())['count'] == 1
        with engine.begin() as connection:
            if change in {'locked', 'noIndex'}:
                connection.execute(update(tables['content']).values(**{change: 1}))
            elif change == 'unpublished':
                connection.execute(update(tables['content']).values(published=0))
            elif change == 'body_removed':
                connection.execute(update(tables['version']).values(detail='', markdown=''))
            else:
                connection.execute(insert(tables['version']), dict(id=2, content_id=1, status=1,
                    detail='<p>New approved body.</p>', created=datetime(2026, 12, 3)))
        assert candidates(repo.for_public_request())['count'] == 1
        assert candidates(repo.for_request())['count'] == 0
    finally:
        repo.close_public_cache()


def test_api_update_and_delete_invalidate_editorial_snapshot(native_source):
    _, factory, _ = native_source
    repo = LegacyPostgresDatabase(factory)
    try:
        assert candidates(repo.for_public_request())['count'] == 1
        current = repo.for_request().get_content('biography', 'old-person')
        changed = dict(current, summary='Substantively edited biography',
            updated={'date': datetime.now(timezone.utc).date().isoformat(), 'label': 'Reviewed today'})
        repo.for_request().replace_content('biography', 'old-person', changed, document_etag(current))
        assert candidates(repo.for_public_request())['count'] == 0
        repo.for_request().delete_content('biography', 'old-person', document_etag(changed))
        assert candidates(repo.for_public_request())['count'] == 0
        assert repo.for_public_request().get_content('biography', 'old-person') is None
    finally:
        repo.close_public_cache()


def test_api_delete_invalidates_a_warm_eligible_queue(native_source):
    _, factory, _ = native_source
    repo = LegacyPostgresDatabase(factory)
    try:
        assert candidates(repo.for_public_request())['count'] == 1
        current = repo.for_request().get_content('biography', 'old-person')
        repo.for_request().delete_content('biography', 'old-person', document_etag(current))
        assert candidates(repo.for_public_request())['count'] == 0
    finally:
        repo.close_public_cache()


def test_http_fresh_native_queue_rechecks_external_visibility(native_source):
    engine, _, _ = native_source
    # TestClient runs requests on another thread; share one local SQLite database.
    http_engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    with engine.connect() as origin, http_engine.connect() as target:
        origin.connection.driver_connection.backup(target.connection.driver_connection)
    repo = LegacyPostgresDatabase(sessionmaker(http_engine))
    content = Table('content', MetaData(), autoload_with=http_engine)
    app = create_app(environ={'DATABASE_BACKEND': 'mock', 'API_KEY': 'native-owner'})
    app.state.database = repo
    headers = {'Authorization': 'Bearer native-owner'}
    path = '/api/content/refresh-candidates'
    try:
        with TestClient(app) as client:
            first = client.get(path, headers=headers)
            assert first.status_code == 200, first.text
            assert first.json()['results'][0]['historical_hits'] == 50
            with http_engine.begin() as connection:
                connection.execute(update(content).values(locked=1))
            cached = client.get(path, headers=headers)
            assert cached.status_code == 200 and cached.json()['count'] == 0
            fresh = client.get(path, params={'fresh': 'true'}, headers=headers)
            assert fresh.status_code == 200, fresh.text
            assert fresh.headers['Cache-Control'] == 'no-store'
            assert fresh.json()['count'] == 0
    finally:
        repo.close_public_cache()
        http_engine.dispose()
