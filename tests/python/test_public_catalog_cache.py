"""Public requests reuse validated data; writes and edit preconditions stay fresh."""

from copy import deepcopy
from threading import Event
import time

import pytest

from pythoncontent.content_versions import document_etag
from pythoncontent.legacy_database import LegacyPostgresDatabase
from pythoncontent.mock_data import BIOGRAPHIES
from test_legacy_database import source


def test_distinct_public_queries_share_one_database_read(source, monkeypatch):
    _, factory, _ = source
    calls = []
    original = LegacyPostgresDatabase._read
    def counted(self, session):
        calls.append(True)
        return original(self, session)
    monkeypatch.setattr(LegacyPostgresDatabase, '_read', counted)
    repo = LegacyPostgresDatabase(factory)
    try:
        assert repo.for_public_request().browse(query='Old').total == 1
        assert repo.for_public_request().browse(query='Person').total == 1
        assert repo.for_public_request().get_by_slug('old-person')['name'] == 'Old Person'
        assert len(calls) == 1
        # Editing API reads remain fresh, independent of the public data cache.
        assert repo.for_request().get_by_slug('old-person')['name'] == 'Old Person'
        assert len(calls) == 1
    finally:
        repo.close_public_cache()


def test_write_invalidates_shared_data_across_request_views(source):
    _, factory, _ = source
    repo = LegacyPostgresDatabase(factory)
    try:
        assert repo.for_public_request().browse(query='new profile').total == 0
        payload = deepcopy(BIOGRAPHIES[0])
        payload.update(slug='new-profile', name='New Profile')
        repo.for_request().create_content(payload)
        assert repo.for_public_request().browse(query='new profile').total == 1
        changed = dict(payload, name='Updated Profile')
        repo.for_request().replace_content('biography', payload['slug'], changed, document_etag(payload))
        assert repo.for_public_request().browse(query='updated profile').total == 1
        repo.for_request().delete_content('biography', payload['slug'], document_etag(changed))
        assert repo.for_public_request().browse(query='updated profile').total == 0
    finally:
        repo.close_public_cache()


def test_cached_results_are_owned_by_the_caller(source):
    _, factory, _ = source
    repo = LegacyPostgresDatabase(factory)
    try:
        first = repo.for_public_request().get_by_slug('old-person')
        first['sections'][0]['paragraphs'][0] = 'Corrupted by caller'
        first['name'] = 'Corrupted'
        card = repo.for_public_request().browse().items[0]
        card['name'] = 'Corrupted card'
        view = repo.for_public_request()
        assert view.get_by_slug('old-person')['name'] == 'Old Person'
        assert view.browse().items[0]['name'] == 'Old Person'
        assert view.get_by_slug('old-person')['sections'][0]['paragraphs'][0] == 'Original body.'
    finally:
        repo.close_public_cache()


def test_stale_snapshot_refreshes_once_without_blocking_readers():
    from pythoncontent.read_cache import PublicReadCache
    now = [0.0]
    entered, release = Event(), Event()
    calls = []
    def load():
        calls.append(True)
        if len(calls) == 2:
            entered.set()
            assert release.wait(timeout=3)
        return len(calls)
    cache = PublicReadCache(ttl_seconds=10, stale_seconds=30, clock=lambda:now[0])
    try:
        assert cache.get(load) == 1
        now[0] = 10
        assert cache.get(load) == 1
        assert entered.wait(timeout=2)
        assert cache.get(load) == 1
        assert len(calls) == 2
        release.set()
        deadline = time.monotonic() + 2
        while cache.get(load) != 2:
            assert time.monotonic() < deadline
            time.sleep(0.001)
    finally:
        release.set()
        cache.close()


def test_invalidating_in_flight_refresh_rejects_its_old_result():
    from pythoncontent.read_cache import PublicReadCache
    now = [0.0]
    entered, release = Event(), Event()
    calls = []
    def load():
        calls.append(True)
        version = len(calls)
        if version == 2:
            entered.set()
            assert release.wait(timeout=3)
        return version
    cache = PublicReadCache(ttl_seconds=10, clock=lambda:now[0])
    try:
        assert cache.get(load) == 1
        now[0] = 10
        assert cache.get(load) == 1
        assert entered.wait(timeout=2)
        cache.invalidate()
        release.set()
        assert cache.get(load) == 3
    finally:
        release.set()
        cache.close()


def test_middleware_uses_shared_reads_only_for_pages_and_fresh_reads_for_all_apis():
    from types import SimpleNamespace
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from pythoncontent.tenancy import TenantMiddleware, TenantRegistry
    class Repository:
        def for_public_request(self):
            return SimpleNamespace(public=True)
        def for_request(self):
            return SimpleNamespace(public=False)
    repo = Repository()
    application = FastAPI()
    application.state.tenants = TenantRegistry.from_json('[{"id":"default","name":"Biog","domains":["testserver"]}]')
    application.state.site_runtimes = SimpleNamespace(get=lambda _:SimpleNamespace(database=repo,agent_keys=None,theme='biog'))
    application.add_middleware(TenantMiddleware)
    def inspect(request: Request):
        return {'public':request.state.database.public}
    for path in ['/probe','/api/content','/api/biographies','/api/content/biography/person','/health']:
        application.add_api_route(path, inspect, methods=['GET','POST'])
    with TestClient(application) as client:
        assert client.get('/probe').json() == {'public':True}
        assert client.get('/api/content').json() == {'public':False}
        assert client.get('/api/biographies').json() == {'public':False}
        assert client.get('/api/content', headers={'Authorization':'Bearer agent'}).json() == {'public':False}
        assert client.get('/api/content/biography/person').json() == {'public':False}
        assert client.get('/health').json() == {'public':False}
        assert client.post('/probe').json() == {'public':False}
        assert client.get('/probe', headers={'Cache-Control':'no-cache'}).json() == {'public':True}
        assert client.get('/probe', headers={'Pragma':'no-cache'}).json() == {'public':True}
        assert client.get('/probe', headers={'Authorization':'Bearer preview'}).json() == {'public':False}
        assert client.get('/probe', headers={'X-API-Key':'preview','Cookie':'consent=accepted'}).json() == {'public':False}
        assert client.get('/api/content', headers={'Authorization':'Bearer agent','Cache-Control':'no-cache'}).json() == {'public':False}


@pytest.mark.parametrize('headers', [
    {'Cookie': 'laravel_session=old-session; XSRF-TOKEN=old-token'},
    {'Cookie': 'consent=accepted'},
    {'Cache-Control': 'no-cache'},
    {'Pragma': 'no-cache'},
])
def test_html_bypass_reuses_public_catalog_without_reloading_all_content(source, monkeypatch, headers):
    import asyncio
    from types import SimpleNamespace
    import httpx
    from fastapi import FastAPI, Request
    from fastapi.responses import HTMLResponse
    from pythoncontent.page_cache import PageCache, PageCacheMiddleware
    from pythoncontent.tenancy import TenantMiddleware, TenantRegistry

    _, factory, _ = source
    repo = LegacyPostgresDatabase(factory)
    reads = []
    original = LegacyPostgresDatabase._read
    def counted(self, session):
        reads.append(True)
        return original(self, session)
    monkeypatch.setattr(LegacyPostgresDatabase, '_read', counted)
    application = FastAPI()
    application.state.tenants = TenantRegistry.from_json('[{"id":"default","name":"Biog","domains":["testserver"]}]')
    application.state.site_runtimes = SimpleNamespace(get=lambda _:SimpleNamespace(database=repo,agent_keys=None,theme='biog'))
    application.state.page_cache = PageCache()
    application.add_middleware(PageCacheMiddleware)
    application.add_middleware(TenantMiddleware)
    renders = []
    @application.get('/search')
    async def search(request: Request):
        renders.append(True)
        return HTMLResponse(request.state.database.browse(query='Old').items[0]['name'])
    @application.get('/api/content/biography/old-person')
    async def edit_read(request: Request):
        return request.state.database.get_by_slug('old-person')

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application),base_url='http://testserver') as client:
            assert (await client.get('/search')).text == 'Old Person'
            for _ in range(2):
                response = await client.get('/search', headers=headers)
                assert response.status_code == 200 and response.text == 'Old Person'
                assert response.headers['X-Page-Cache'] == 'BYPASS'
            assert len(renders) == 3
            assert len(reads) == 1
            # Editing detail reads must still consult the database every time.
            for _ in range(2):
                assert (await client.get('/api/content/biography/old-person',headers=headers)).status_code == 200
            assert len(reads) == 1
    try:
        asyncio.run(check())
    finally:
        repo.close_public_cache()


def test_prepared_catalog_preserves_search_sort_category_and_summary_semantics():
    from pythoncontent.database import MockDatabase
    from pythoncontent.mock_data import sample_documents, sample_type_documents
    from pythoncontent.public_catalog import PublicCatalog
    documents = {**sample_documents(), **sample_type_documents()}
    reference = MockDatabase(documents=documents)
    catalog = PublicCatalog((list(enumerate(documents.values())), []))
    for query in ['', 'Elon', 'SPACE engineer', 'music performance', '100%_', '  Wonder  ']:
        for category in [None, 'Business', 'Music']:
            for sort in ['name','name_desc']:
                for page in [1,2]:
                    options = dict(query=query, category=category, sort=sort, page=page, page_size=2)
                    assert catalog.browse(**options) == reference.browse(**options)
        assert catalog.list_content_summaries(query=query, page_size=2) == reference.list_content_summaries(query=query, page_size=2)
    assert catalog.category_counts() == reference.category_counts()


def test_concurrent_cold_queries_load_one_snapshot():
    from concurrent.futures import ThreadPoolExecutor
    from pythoncontent.read_cache import PublicReadCache
    entered, release = Event(), Event()
    calls = []
    def load():
        calls.append(True)
        entered.set()
        assert release.wait(timeout=3)
        return 'public snapshot'
    cache = PublicReadCache()
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            first = pool.submit(cache.get, load)
            assert entered.wait(timeout=2)
            others = [pool.submit(cache.get, load) for _ in range(5)]
            release.set()
            assert [future.result(timeout=2) for future in [first, *others]] == ['public snapshot'] * 6
        assert len(calls) == 1
    finally:
        release.set()
        cache.close()


def test_failed_refresh_retains_old_value_and_backs_off_until_hard_expiry():
    from pythoncontent.read_cache import PublicReadCache
    now = [0.0]
    failed = Event()
    calls = []
    def load():
        calls.append(True)
        if len(calls) > 1:
            failed.set()
            raise RuntimeError('unavailable')
        return 'old public data'
    cache = PublicReadCache(ttl_seconds=10, stale_seconds=20, clock=lambda:now[0])
    try:
        assert cache.get(load) == 'old public data'
        now[0] = 10
        assert cache.get(load) == 'old public data'
        assert failed.wait(timeout=2)
        with cache._condition:
            assert cache._condition.wait_for(lambda:not cache._loading, timeout=2)
        now[0] = 11
        assert cache.get(load) == 'old public data'
        assert len(calls) == 2
        now[0] = 30
        with pytest.raises(RuntimeError, match='unavailable'):
            cache.get(load)
    finally:
        cache.close()


def test_cache_shutdown_drains_the_background_database_worker():
    from concurrent.futures import ThreadPoolExecutor
    from pythoncontent.read_cache import PublicReadCache
    now = [0.0]
    entered, release = Event(), Event()
    calls = []
    def load():
        calls.append(True)
        if len(calls) > 1:
            entered.set()
            assert release.wait(timeout=3)
        return 'snapshot'
    cache = PublicReadCache(ttl_seconds=10, clock=lambda:now[0])
    try:
        cache.get(load)
        now[0] = 10
        cache.get(load)
        assert entered.wait(timeout=2)
        with ThreadPoolExecutor(max_workers=1) as pool:
            closing = pool.submit(cache.close)
            assert not closing.done()
            release.set()
            closing.result(timeout=2)
    finally:
        release.set()
        cache.close()


@pytest.mark.parametrize('variable,value', [
    ('CONTENT_CACHE_TTL_SECONDS','nan'), ('CONTENT_CACHE_TTL_SECONDS','-1'),
    ('CONTENT_CACHE_STALE_SECONDS','inf'), ('CONTENT_CACHE_WARMUP','private-invalid-value'),
])
def test_public_cache_settings_fail_without_echoing_values(variable, value):
    from pythoncontent.read_cache import PublicReadCache
    with pytest.raises(ValueError) as error:
        PublicReadCache.from_environment({variable:value})
    assert variable in str(error.value)
    assert 'private-invalid-value' not in str(error.value)
