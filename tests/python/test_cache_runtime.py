"""Cache limits belong to an application, not to each individual tenant."""
import pytest

from pythoncontent.cache_resources import CacheResources, CacheSettings, MiB
from pythoncontent.main import create_app
from pythoncontent.site_runtime import SiteRuntimeRegistry
from pythoncontent.tenancy import TenantRegistry
from test_legacy_database import source


def test_application_uses_supplied_cache_environment():
    app = create_app(environ={'DATABASE_BACKEND':'mock', 'CACHE_MEMORY_MAX_BYTES':str(80 * MiB),
                              'PAGE_CACHE_MAX_BYTES':str(16 * MiB)})
    assert app.state.page_cache.max_bytes == 16 * MiB
    assert app.state.cache_resources.settings.content_max_bytes == 64 * MiB


def test_application_rejects_overallocated_cache_settings_before_runtime_creation(monkeypatch):
    import pythoncontent.main as main
    def forbidden(*args, **kwargs):
        pytest.fail('Invalid cache settings must fail before constructing database runtimes')
    monkeypatch.setattr(main, 'create_runtime', forbidden)
    with pytest.raises(ValueError, match='CACHE_MEMORY_MAX_BYTES'):
        create_app(environ={'DATABASE_BACKEND':'mock', 'CACHE_MEMORY_MAX_BYTES':'10',
                            'PAGE_CACHE_MAX_BYTES':'8', 'CONTENT_CACHE_MAX_BYTES':'8'})


def test_all_site_and_request_views_share_one_content_budget_and_build_gate():
    tenants = TenantRegistry.from_json('[{"id":"alpha","name":"Alpha","domains":["a.test"],"database_env_prefix":"ALPHA","api_key_env":"KEY_ALPHA"},{"id":"beta","name":"Beta","domains":["b.test"],"database_env_prefix":"BETA","api_key_env":"KEY_BETA"}]')
    env = {'ALPHA_DATABASE_URL':'postgresql://alpha:password@localhost/alpha',
           'BETA_DATABASE_URL':'postgresql://beta:password@localhost/beta',
           'KEY_ALPHA':'owner-a','KEY_BETA':'owner-b', 'CONTENT_CACHE_WARMUP':'false'}
    resources = CacheResources(CacheSettings())
    registry = SiteRuntimeRegistry.from_environment(tenants, env, cache_resources=resources)
    try:
        for site in ('alpha','beta'):
            repo = registry.get(site).database
            assert repo._public_cache.resources is resources
            assert repo.for_request()._public_cache.resources is resources
            assert repo.for_public_request()._public_cache.resources is resources
    finally:
        registry.close()


def test_catalog_builds_share_a_reentrant_application_gate():
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from threading import Event, Lock
    from pythoncontent.legacy_database import LegacyPostgresDatabase
    from pythoncontent.read_cache import PublicReadCache

    owner = CacheResources(CacheSettings())
    entered, second_started, release = Event(), Event(), Event()
    lock = Lock()
    active = [0, 0]
    calls = []
    class Source(LegacyPostgresDatabase):
        def _read(self, session):
            with lock:
                calls.append(1)
                active[0] += 1
                active[1] = max(active)
                first = len(calls) == 1
            try:
                if first:
                    entered.set()
                    assert release.wait(timeout=3)
                return {name:[] for name in ('content','version','attribute','attributekey','image','tag','content_tag')}
            finally:
                with lock:
                    active[0] -= 1
    repositories = [Source(nullcontext, read_cache=PublicReadCache(resources=owner)) for _ in range(2)]
    def second():
        second_started.set()
        return repositories[1]._load_snapshot()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(repositories[0]._load_snapshot)
            assert entered.wait(timeout=2)
            other = pool.submit(second)
            assert second_started.wait(timeout=2)
            release.set()
            assert first.result(timeout=3).list_content() == []
            assert other.result(timeout=3).list_content() == []
        assert len(calls) == 2
        assert active[1] == 1
    finally:
        release.set()
        for repository in repositories:
            repository.close_public_cache()


def test_targeted_api_read_does_not_wait_for_public_catalog_build(source):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from pythoncontent.legacy_database import LegacyPostgresDatabase

    origin, _, _ = source
    engine = create_engine('sqlite://',poolclass=StaticPool,connect_args={'check_same_thread':False})
    with origin.connect() as first, engine.connect() as second:
        first.connection.driver_connection.backup(second.connection.driver_connection)
    entered, release, api_done = Event(), Event(), Event()
    class Source(LegacyPostgresDatabase):
        def _read(self, session):
            entered.set()
            assert release.wait(timeout=3)
            return {name:[] for name in ('content','version','attribute','attributekey','image','tag','content_tag')}
    repo = Source(sessionmaker(engine))
    def read_api():
        try:
            return repo.for_request().get_by_slug('old-person')
        finally:
            api_done.set()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            build = pool.submit(repo._load_snapshot)
            assert entered.wait(timeout=2)
            api = pool.submit(read_api)
            try:
                assert api_done.wait(timeout=1), 'A targeted API query waited for an unrelated public cache rebuild'
            finally:
                release.set()
            assert api.result(timeout=3)['name'] == 'Old Person'
            assert build.result(timeout=3).list_content() == []
    finally:
        release.set()
        repo.close_public_cache()
        engine.dispose()


def test_injected_real_registry_adopts_its_existing_content_owner(source):
    from pythoncontent.agent_keys import InMemoryAgentKeyStore
    from pythoncontent.legacy_database import LegacyPostgresDatabase
    from pythoncontent.site_runtime import SiteRuntime
    _, factory, _ = source
    tenants = TenantRegistry.from_json('[{"id":"default","name":"Site","domains":["testserver"]}]')
    repo = LegacyPostgresDatabase(factory)
    registry = SiteRuntimeRegistry({'default':SiteRuntime(tenants.tenants[0],repo,InMemoryAgentKeyStore())})
    app = create_app(tenants=tenants,site_runtimes=registry,environ={'DATABASE_BACKEND':'postgres'})
    assert app.state.cache_resources is repo._public_cache.resources


def test_injected_real_registry_cannot_silently_bypass_supplied_limits(source):
    from pythoncontent.agent_keys import InMemoryAgentKeyStore
    from pythoncontent.legacy_database import LegacyPostgresDatabase
    from pythoncontent.site_runtime import SiteRuntime
    _, factory, _ = source
    tenants = TenantRegistry.from_json('[{"id":"default","name":"Site","domains":["testserver"]}]')
    repo = LegacyPostgresDatabase(factory)
    registry = SiteRuntimeRegistry({'default':SiteRuntime(tenants.tenants[0],repo,InMemoryAgentKeyStore())})
    with pytest.raises(ValueError,match='[Cc]ache'):
        create_app(tenants=tenants,site_runtimes=registry,environ={'CACHE_MEMORY_MAX_BYTES':'2048',
                   'PAGE_CACHE_MAX_BYTES':'1024','CONTENT_CACHE_MAX_BYTES':'1024'})


def test_duck_registry_must_supply_the_owner_used_by_its_cached_repository(source):
    from types import SimpleNamespace
    from pythoncontent.legacy_database import LegacyPostgresDatabase
    _, factory, _ = source
    tenants = TenantRegistry.from_json('[{"id":"default","name":"Site","domains":["testserver"]}]')
    repo = LegacyPostgresDatabase(factory)
    registry = SimpleNamespace(get=lambda _:SimpleNamespace(database=repo,agent_keys=None,theme='editorial'))
    with pytest.raises(ValueError,match='[Cc]ache'):
        create_app(tenants=tenants,site_runtimes=registry,environ={'DATABASE_BACKEND':'postgres'})
