"""Cache limits belong to an application, not to each individual tenant."""
import pytest

from pythoncontent.cache_resources import CacheResources, CacheSettings, MiB
from pythoncontent.main import create_app
from pythoncontent.site_runtime import SiteRuntimeRegistry
from pythoncontent.tenancy import TenantRegistry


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
