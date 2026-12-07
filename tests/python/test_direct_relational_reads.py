"""Fresh API operations must not construct or refill whole-site caches."""
from copy import deepcopy
from datetime import datetime

import pytest
from sqlalchemy import insert, update

from pythoncontent.content_versions import document_etag
from pythoncontent.legacy_database import LegacyPostgresDatabase
from pythoncontent.mock_data import BIOGRAPHIES
from test_legacy_database import source


def forbid_catalog_rebuilds(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('API operation rebuilt the full-site catalog')
    monkeypatch.setattr(LegacyPostgresDatabase, '_load_snapshot', forbidden)
    monkeypatch.setattr(LegacyPostgresDatabase, '_read', forbidden)
    return forbidden


def test_detail_reads_query_current_record_without_snapshot_or_whole_table_read(source, monkeypatch):
    engine, factory, tables = source
    repo = LegacyPostgresDatabase(factory)
    forbid_catalog_rebuilds(monkeypatch)
    assert repo.for_request().get_content('biography', 'old-person')['summary'] == 'Original summary'
    with engine.begin() as connection:
        connection.execute(update(tables['version']).values(summary='Updated directly in PostgreSQL'))
    assert repo.for_request().get_content('biography', 'old-person')['summary'] == 'Updated directly in PostgreSQL'
    assert repo.for_request().get_content('biography', 'absent') is None


def test_list_queries_return_fresh_paginated_results_without_catalog(source, monkeypatch):
    engine, factory, tables = source
    repo = LegacyPostgresDatabase(factory)
    forbid_catalog_rebuilds(monkeypatch)
    page = repo.for_request().list_content_summaries(kind='biography', query='Original', page_size=1)
    assert page['total'] == 1 and page['items'][0]['slug'] == 'old-person'
    with engine.begin() as connection:
        connection.execute(update(tables['version']).values(summary='Changed summary'))
    assert repo.for_request().list_content_summaries(query='Original')['total'] == 0


def test_create_replace_delete_only_invalidate_caches_and_return_fresh_results(source, monkeypatch):
    _, factory, _ = source
    repo = LegacyPostgresDatabase(factory)
    forbid_catalog_rebuilds(monkeypatch)
    payload = deepcopy(BIOGRAPHIES[0])
    saved = repo.for_request().create_content(payload)
    assert saved == payload
    read = repo.for_request().get_content(payload['kind'], payload['slug'])
    assert read == payload
    replacement = dict(payload, summary='Fresh replacement')
    repo.for_request().replace_content(payload['kind'], payload['slug'], replacement, document_etag(read))
    assert repo.for_request().get_content(payload['kind'], payload['slug']) == replacement
    repo.for_request().delete_content(payload['kind'], payload['slug'], document_etag(replacement))
    assert repo.for_request().get_content(payload['kind'], payload['slug']) is None


def test_direct_detail_matches_legacy_projection_with_collisions_and_related_cards(source):
    engine, factory, tables = source
    with engine.begin() as connection:
        connection.execute(insert(tables['content']), [
            dict(id=2, type='category', title='Actors', seoUrl='actors', published=1),
            dict(id=3, type='biography', title='Second', seoUrl='old-person', published=1, content_category_id=2),
            dict(id=4, type='biography', title='Third', seoUrl='Old Person', published=1, content_category_id=2),
            dict(id=5, type='biography', title='Fourth', seoUrl='old-person-4', published=1, content_category_id=2),
            dict(id=6, type='biography', title='Fifth', seoUrl='fifth', published=1, content_category_id=2),
        ])
        connection.execute(update(tables['content']).where(tables['content'].c.id == 1).values(content_category_id=2))
        connection.execute(insert(tables['version']), [dict(id=i,content_id=i,status=1,summary=f'Summary {i}',detail='<p>Body.</p>',created=datetime(2020,1,1)) for i in range(3,7)])
    reference = LegacyPostgresDatabase(factory)._load_snapshot()
    repo = LegacyPostgresDatabase(factory)
    for document in reference.list_content():
        assert repo.for_request().get_content(document['kind'], document['slug']) == document


def test_fresh_discovery_and_editorial_queries_do_not_build_catalog(source, monkeypatch):
    _, factory, _ = source
    repo = LegacyPostgresDatabase(factory)
    forbid_catalog_rebuilds(monkeypatch)
    view = repo.for_request()
    result = view.link_discovery().candidates(['Old Person'])
    assert result['count'] == 1 and result['results'][0]['slug'] == 'old-person'
    assert view.link_discovery().validate([{'kind':'biography','slug':'old-person'}])['all_valid']
    assert not view.editorial_queue().candidates()['popularity_available']


def test_http_content_api_calls_never_rebuild_caches(source, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from pythoncontent.main import create_app
    from pythoncontent.read_cache import PublicReadCache

    origin, _, _ = source
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    with origin.connect() as first, engine.connect() as second:
        first.connection.driver_connection.backup(second.connection.driver_connection)
    repo = LegacyPostgresDatabase(sessionmaker(engine), read_cache=PublicReadCache(warmup=False))
    app = create_app(environ={'DATABASE_BACKEND':'mock', 'API_KEY':'owner'})
    app.state.database = repo
    forbid_catalog_rebuilds(monkeypatch)
    headers = {'Authorization':'Bearer owner'}
    payload = deepcopy(BIOGRAPHIES[0])
    try:
        with TestClient(app) as client:
            for path in ['/api/content/biography/old-person', '/api/biographies/old-person', '/api/biographies', '/api/content', '/api/content/refresh-candidates']:
                response = client.get(path, headers=headers)
                assert response.status_code == 200, response.text
            response = client.post('/api/content/link-candidates', json={'queries':['Old Person']}, headers=headers)
            assert response.status_code == 200 and response.json()['count'] == 1
            response = client.post('/api/content/validate-links', json={'targets':[{'kind':'biography','slug':'old-person'}]}, headers=headers)
            assert response.status_code == 200 and response.json()['all_valid']
            for unknown in ('/api', '/api/does-not-exist'):
                assert client.get(unknown).status_code == 404
            created = client.post('/api/content', json=payload, headers=headers)
            assert created.status_code == 201, created.text
            path = f"/api/content/{payload['kind']}/{payload['slug']}"
            current = client.get(path)
            changed = client.patch(path, json={'summary':'Updated through HTTP'}, headers={**headers,'If-Match':current.headers['ETag']})
            assert changed.status_code == 200, changed.text
            assert client.delete(path, headers={**headers,'If-Match':changed.headers['ETag']}).status_code == 204
    finally:
        repo.close_public_cache()
        engine.dispose()


def test_api_edits_and_public_catalog_interpret_native_dependencies_identically(source):
    _, factory, _ = source
    repo = LegacyPostgresDatabase(factory)
    payload = deepcopy(BIOGRAPHIES[0])
    payload.update(subtitle='Custom API subtitle', role='Custom API role')
    repo.create_content(payload)
    direct = repo.for_request().get_content(payload['kind'], payload['slug'])
    public = repo._load_snapshot().get_content(payload['kind'], payload['slug'])
    assert direct == public == payload


def test_api_biography_list_filters_sorts_and_pages_without_building_catalog(source, monkeypatch):
    _, factory, _ = source
    repo = LegacyPostgresDatabase(factory)
    expected = repo.for_public_request().browse(query='Old', category='Other', page=1, page_size=1, sort='name_desc')
    forbid_catalog_rebuilds(monkeypatch)
    assert repo.for_request().browse(query='Old', category='Other', page=1, page_size=1, sort='name_desc') == expected


def test_related_cards_use_identical_empty_category_normalization(source):
    engine, factory, tables = source
    with engine.begin() as connection:
        connection.execute(insert(tables['content']), [
            dict(id=2, type='category', title='   ', seoUrl='empty-category', published=1),
            dict(id=3, type='biography', title='Other Person', seoUrl='other-person', published=1),
        ])
        connection.execute(update(tables['content']).where(tables['content'].c.id == 1).values(content_category_id=2))
    repo = LegacyPostgresDatabase(factory)
    assert repo.for_request().get_by_slug('old-person') == repo._load_snapshot().get_content('biography','old-person')


def test_postgres_native_transport_preserves_metadata_across_api_and_public_reads():
    import os
    from uuid import uuid4
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from pythoncontent.legacy_schema import legacy_metadata

    url = os.environ.get('TEST_DIRECT_POSTGRES_URL')
    if not url:
        pytest.skip('Set TEST_DIRECT_POSTGRES_URL for transactional local PostgreSQL verification')
    engine = create_engine(url, connect_args={'connect_timeout':3})
    prefix = 'cache_test_' + uuid4().hex[:12] + '_'
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                legacy_metadata(prefix).create_all(connection)
                repo = LegacyPostgresDatabase(sessionmaker(bind=connection, join_transaction_mode='create_savepoint'), table_prefix=prefix)
                payload = deepcopy(BIOGRAPHIES[0])
                payload.update(subtitle='Exact PostgreSQL subtitle', role='Exact PostgreSQL role')
                repo.create_content(payload)
                assert repo.for_request().get_content(payload['kind'],payload['slug']) == payload
                assert repo._load_snapshot().get_content(payload['kind'],payload['slug']) == payload
                # Cross a batch boundary with native rows that have no Python
                # presentation overrides, exercising related cards and duplicate
                # legacy alias precedence in the streamed catalog.
                native_content = repo._tables['content']
                category_id = connection.execute(native_content.select().where(native_content.c.seoUrl == payload['slug'])).mappings().one()['content_category_id']
                for number in range(40):
                    slug = 'duplicate-slug' if number in (0,39) else f'source-{number}'
                    identifier = connection.execute(insert(native_content).values(type='biography',seoUrl=slug,title=f'Source {number}',published=1,content_category_id=category_id)).inserted_primary_key[0]
                    connection.execute(insert(repo._tables['version']).values(content_id=identifier,status=1,summary=f'Summary {number}',detail=f'<p>Body {number}.</p>'))
                with repo.session_factory() as session:
                    reference = repo._snapshot_from_rows(repo._read(session))
                streamed = repo._load_snapshot()
                assert streamed.list_content() == reference.list_content()
                assert streamed.category_counts() == reference.category_counts()
                assert streamed.get_alias('/duplicate-slug') == reference.get_alias('/duplicate-slug')
                with repo.session_factory() as session:
                    baseline, _ = repo._project(repo._read(session))
                assert baseline[0][1] == payload
                def no_aggregate(session):
                    pytest.fail('PostgreSQL catalog construction loaded all source tables at once')
                repo._read = no_aggregate
                assert repo._load_snapshot().get_content(payload['kind'],payload['slug']) == payload
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_fresh_alias_lookup_does_not_build_catalog(source, monkeypatch):
    _, factory, _ = source
    repo = LegacyPostgresDatabase(factory)
    forbid_catalog_rebuilds(monkeypatch)
    assert repo.for_request().get_alias('/old-person') == {'kind':'biography','slug':'old-person'}
    assert repo.for_request().get_alias('/api/does-not-exist') is None


def test_streamed_catalog_does_not_invent_aliases_for_blank_legacy_slug(source):
    engine, factory, tables = source
    with engine.begin() as connection:
        connection.execute(update(tables['content']).values(seoUrl='   '))
    repo = LegacyPostgresDatabase(factory)
    reference = repo._load_snapshot()
    with repo.session_factory() as session:
        streamed = repo._load_streamed_snapshot(session)
    assert streamed.get_alias('/') == reference.get_alias('/') is None
    assert streamed.get_alias('/biography/') == reference.get_alias('/biography/') is None


def test_postgres_streamed_catalog_uses_one_snapshot_across_concurrent_updates(monkeypatch):
    import os
    from uuid import uuid4
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from pythoncontent.legacy_schema import legacy_metadata
    from pythoncontent.relational_reads import RelationalReader

    url = os.environ.get('TEST_DIRECT_POSTGRES_URL')
    if not url:
        pytest.skip('Set TEST_DIRECT_POSTGRES_URL for local PostgreSQL verification')
    engine = create_engine(url,connect_args={'connect_timeout':3})
    prefix = 'cache_test_' + uuid4().hex[:12] + '_'
    metadata = legacy_metadata(prefix)
    repo = None
    try:
        with engine.begin() as connection:
            metadata.create_all(connection)
            connection.execute(insert(metadata.tables[prefix+'content']),[
                dict(id=i,type='biography',seoUrl=f'source-{i}',title=f'Source {i}',published=1)
                for i in range(1,41)])
            connection.execute(insert(metadata.tables[prefix+'version']),[
                dict(content_id=i,status=1,summary='Original',detail='<p>Body.</p>') for i in range(1,41)])
        original = RelationalReader.batches
        changed = []
        def concurrent_update(reader, *args, **kwargs):
            for batch in original(reader,*args,**kwargs):
                yield batch
                if not changed:
                    with engine.begin() as connection:
                        connection.execute(update(metadata.tables[prefix+'version']).values(summary='Changed'))
                    changed.append(True)
        monkeypatch.setattr(RelationalReader,'batches',concurrent_update)
        repo = LegacyPostgresDatabase(sessionmaker(engine),table_prefix=prefix)
        snapshot = repo._load_snapshot()
        assert len(snapshot.list_content()) == 40
        assert {document['summary'] for document in snapshot.list_content()} == {'Original'}
        assert {document['summary'] for document in repo._load_snapshot().list_content()} == {'Changed'}
    finally:
        if repo is not None:
            repo.close_public_cache()
        metadata.drop_all(engine)
        engine.dispose()
