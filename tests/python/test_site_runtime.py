"""Isolated site runtimes; no test connects to a PostgreSQL server."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine

from pythoncontent import runtime
from pythoncontent.agent_keys import ContentScope, PostgresAgentKeyStore
from pythoncontent.mock_data import sample_type_documents
from pythoncontent.tenancy import Tenant, TenantMiddleware, TenantRegistry
from test_site_configuration import build, environment, sites


def test_mock_sites_have_independent_storage_and_agent_keys():
    registry = build(env={'DATABASE_BACKEND': 'mock'})
    first, second = registry.get('default'), registry.get('people')
    assert len(first.database.list_content()) == 9
    assert second.database.list_content() == []
    assert first.database.tenant_id == 'default' and second.database.tenant_id == 'people'
    document = next(iter(sample_type_documents().values()))
    first.database.save({**document, 'title': 'Biog text'})
    second.database.save({**document, 'title': 'People text'})
    assert first.database.get_content(document['kind'], document['slug'])['title'] == 'Biog text'
    assert second.database.get_content(document['kind'], document['slug'])['title'] == 'People text'
    key = first.agent_keys.issue('default', 'reader', [ContentScope.READ])
    assert first.agent_keys.authenticate('default', key.secret)
    assert second.agent_keys.authenticate('default', key.secret) is None
    assert first.theme == 'editorial' and second.theme == 'modern'
    assert first.engine is second.engine is None
    with pytest.raises((FrozenInstanceError, AttributeError)):
        second.tenant = first.tenant
    with pytest.raises(KeyError):
        registry.get('unknown')
    registry.close()


def test_postgres_engines_are_bounded_lazy_distinct_and_share_their_key_store_sessions(monkeypatch):
    engines, calls = [], []
    def factory(url, **options):
        calls.append((url, options))
        engine = create_engine('sqlite://')  # Distinct harmless pools; no connection opened.
        engines.append(engine)
        return engine
    monkeypatch.setattr(runtime, 'create_engine', factory)
    registry = build()
    assert len(calls) == 2
    for site_id, engine in zip(('default', 'people'), engines):
        site = registry.get(site_id)
        assert site.engine is engine
        assert site.database.session_factory.kw['bind'] is engine
        assert isinstance(site.agent_keys, PostgresAgentKeyStore)
        assert site.agent_keys.session_factory is site.database.session_factory
        assert site.database.tenant_id == site_id
        assert 'private-password' not in repr(site)
    assert calls[0][0].database == 'biog' and calls[1][0].database == 'people'
    assert all(options['pool_pre_ping'] for _, options in calls)
    assert all(options['pool_size'] + options['max_overflow'] <= 10 for _, options in calls)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(lambda _: registry.get('people') is registry.get('people'), range(40)))
    assert len(calls) == 2
    disposed = []
    for engine in engines:
        monkeypatch.setattr(engine, 'dispose', lambda engine=engine: disposed.append(engine))
    registry.close()
    assert disposed == engines


def test_namespaced_url_keeps_reserved_password_and_does_not_use_global_credentials(monkeypatch):
    urls = []
    monkeypatch.setattr(runtime, 'create_engine', lambda url, **_: urls.append(url) or create_engine('sqlite://'))
    tenants = TenantRegistry((sites().tenants[0],))
    registry = build(tenants, {'BIOG_DATABASE_URL': 'postgresql://biog:p%40ss%3A%2F@localhost/biog',
                             'PGSQL_PASSWORD': 'incomplete-global-credentials'})
    assert urls[0].password == 'p@ss:/' and urls[0].database == 'biog'
    assert urls[0].query['sslmode'] == 'prefer'
    registry.close()


def test_legacy_single_default_configuration_preserves_storage_partition(monkeypatch):
    monkeypatch.setattr(runtime, 'create_engine', lambda *_args, **_kwargs: create_engine('sqlite://'))
    tenants = TenantRegistry((Tenant(id='default', name='Biog', domains=('biog.example',)),))
    registry = build(tenants, {'DATABASE_URL': 'postgresql://user:password@localhost/old'})
    assert registry.get('default').database.tenant_id == 'default'
    registry.close()


def test_invalid_later_site_is_validated_before_any_pool_is_created(monkeypatch):
    calls = []
    monkeypatch.setattr(runtime, 'create_engine', lambda *_args, **_kwargs: calls.append(True))
    env = environment()
    del env['PEOPLE_DB_PASSWORD']
    with pytest.raises(ValueError):
        build(env=env)
    assert calls == []


def test_factory_failure_disposes_already_created_pools_and_sanitizes_error(monkeypatch):
    engine = create_engine('sqlite://')
    disposed = []
    monkeypatch.setattr(engine, 'dispose', lambda: disposed.append(True))
    count = 0
    def factory(*_args, **_kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError('connection private-password owner-secret')
        return engine
    monkeypatch.setattr(runtime, 'create_engine', factory)
    with pytest.raises(ValueError) as error:
        build()
    assert disposed == [True]
    assert 'private-password' not in str(error.value) and 'owner-secret' not in str(error.value)


def test_middleware_binds_fixed_site_services_without_global_mutation():
    app = FastAPI()
    app.state.tenants = sites()
    app.state.site_runtimes = build(env={'DATABASE_BACKEND': 'mock'})
    app.state.database = object()  # Selecting a site must never touch this legacy field.
    app.add_middleware(TenantMiddleware)
    @app.get('/')
    def current(request: Request):
        site = app.state.site_runtimes.get(request.state.tenant.id)
        assert request.state.database is site.database
        assert request.state.agent_keys is site.agent_keys
        return {'site': request.state.tenant.id, 'theme': request.state.theme}
    client = TestClient(app)
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda host: client.get('/', headers={'host': host}).json(),
                                  ['biog.example', 'people.example'] * 10))
    assert responses == [{'site': 'default', 'theme': 'editorial'}, {'site': 'people', 'theme': 'modern'}] * 10
    assert client.get('/', headers={'host': 'unknown.example'}).status_code == 404
    assert client.get('/', headers={'host': 'bad/host'}).status_code == 400
    app.state.site_runtimes.close()


def test_registry_mapping_is_readonly_and_copied_from_the_callers_mapping():
    from pythoncontent.site_runtime import SiteRuntimeRegistry
    first = build(env={'DATABASE_BACKEND': 'mock'}).get('default')
    mapping = {'default': first}
    registry = SiteRuntimeRegistry(mapping)
    mapping.clear()
    assert registry.get('default') is first
    with pytest.raises(TypeError):
        registry._sites['default'] = None


def test_shutdown_attempts_every_engine_even_when_one_dispose_fails(monkeypatch):
    from pythoncontent.site_runtime import SiteRuntime, SiteRuntimeRegistry
    fixtures = build(env={'DATABASE_BACKEND': 'mock'})
    disposed = []
    class Engine:
        def __init__(self, identifier):
            self.identifier = identifier
        def dispose(self):
            disposed.append(self.identifier)
            if self.identifier == 'default':
                raise RuntimeError('private-password')
    registry = SiteRuntimeRegistry({site_id: SiteRuntime(site.tenant, site.database, site.agent_keys, Engine(site_id))
                                    for site_id in ('default', 'people') for site in [fixtures.get(site_id)]})
    with pytest.raises(RuntimeError) as error:
        registry.close()
    assert disposed == ['default', 'people']
    assert 'private-password' not in str(error.value)


def test_public_warmup_keeps_other_domains_available_when_one_database_fails():
    from types import SimpleNamespace
    from pythoncontent.site_runtime import SiteRuntime, SiteRuntimeRegistry
    fixtures = build(env={'DATABASE_BACKEND':'mock'})
    warmed = []
    def fail():
        raise RuntimeError('private-password')
    registry = SiteRuntimeRegistry({
        'default':SiteRuntime(fixtures.get('default').tenant, SimpleNamespace(warm_public_cache=fail), None),
        'people':SiteRuntime(fixtures.get('people').tenant, SimpleNamespace(warm_public_cache=lambda:warmed.append('people')), None),
    })
    registry.warm_public_caches()
    assert warmed == ['people']


def test_unconfigured_multiple_sites_cannot_implicitly_use_mock_storage():
    tenants = TenantRegistry(tuple(tenant.model_copy(update={'database_env_prefix': None})
                                   for tenant in sites().tenants))
    with pytest.raises(ValueError, match='database environment prefix'):
        build(tenants, {})
    explicit_mock = build(tenants, {'DATABASE_BACKEND': 'mock'})
    assert explicit_mock.get('default').database.backend == 'mock'
    assert explicit_mock.get('people').database.backend == 'mock'


def test_only_one_unconfigured_default_site_may_implicitly_use_mock_storage():
    default = TenantRegistry((Tenant(id='default', name='Biog', domains=('biog.example',)),))
    registry = build(default, {})
    assert registry.get('default').database.backend == 'mock'
    assert len(registry.get('default').database.list_content()) == 9
    people = TenantRegistry((Tenant(id='people', name='People', domains=('people.example',)),))
    with pytest.raises(ValueError, match='database environment prefix'):
        build(people, {})


def test_each_site_uses_its_prefix_with_url_credentials(monkeypatch):
    monkeypatch.setattr(runtime, 'create_engine', lambda *_args, **_kwargs: create_engine('sqlite://'))
    tenants = TenantRegistry((sites().tenants[0],))
    registry = build(tenants, {'BIOG_DATABASE_URL': 'postgresql://biog:password@localhost/biog',
                             'BIOG_DB_TABLE_PREFIX': 'biog_legacy__',
                             'DB_TABLE_PREFIX': 'ignored_'})
    assert registry.get('default').database.table_prefix == 'biog_legacy__'
    registry.close()


def test_all_site_table_prefixes_validate_before_any_pool_is_created(monkeypatch):
    calls = []
    monkeypatch.setattr(runtime, 'create_engine', lambda *_args, **_kwargs: calls.append(True))
    with pytest.raises(ValueError, match='prefix'):
        build(env={**environment(), 'PEOPLE_DB_TABLE_PREFIX': 'invalid.'})
    assert calls == []
