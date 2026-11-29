"""Short configuration names drive real startup, routing and authentication."""
import json

from fastapi.testclient import TestClient


def test_tenants_uses_short_setting_and_short_owner_key_defaults(monkeypatch):
    from pythoncontent.tenancy import TenantRegistry
    tenants = [
        {'id': 'default', 'name': 'Biog', 'domains': ['preview.example']},
        {'id': 'people', 'name': 'People', 'domains': ['people.example']},
    ]
    monkeypatch.setenv('TENANTS', json.dumps(tenants))
    registry = TenantRegistry.from_environment()
    assert registry.resolve('preview.example') is not None
    assert registry.resolve('preview.example').api_key_env == 'API_KEY'
    assert registry.resolve('people.example').api_key_env == 'API_KEY_PEOPLE'


def test_database_url_from_platform_is_used_by_postgres_runtime(monkeypatch):
    from pythoncontent import runtime
    calls = []
    engine = object()
    monkeypatch.setattr(runtime, 'create_engine', lambda url, **options: calls.append(url) or engine)
    result = runtime.create_runtime({
        'DATABASE_BACKEND': 'postgres',
        'DATABASE_URL': 'postgresql://site:password@database.example/biog-dev?sslmode=require',
    })
    assert result.engine is engine and result.repository.backend == 'postgres'
    assert calls[0].database == 'biog-dev'
    assert calls[0].query['sslmode'] == 'require'


def test_cache_and_s3_use_short_settings(monkeypatch):
    from pythoncontent.page_cache import PageCache
    from pythoncontent.s3_images import S3Settings
    monkeypatch.setenv('PAGE_CACHE_TTL_SECONDS', '2')
    monkeypatch.setenv('PAGE_CACHE_MAX_ENTRIES', '17')
    monkeypatch.setenv('S3_BUCKET', 'preview-assets')
    monkeypatch.setenv('S3_REGION', 'us-west-2')
    cache = PageCache.from_environment()
    storage = S3Settings.from_environment()
    assert cache.ttl_seconds == 2 and cache.max_entries == 17
    assert storage.bucket == 'preview-assets' and storage.region == 'us-west-2'


def test_short_settings_route_and_authorize_each_site_without_live_databases():
    from pythoncontent.main import create_app
    tenants = [
        {'id': 'default', 'name': 'Biog', 'domains': ['preview.example']},
        {'id': 'people', 'name': 'People', 'domains': ['people.example'], 'theme': 'modern'},
    ]
    app = create_app(environ={
        'DATABASE_BACKEND': 'mock', 'TENANTS': json.dumps(tenants),
        'API_KEY': 'owner-a', 'API_KEY_PEOPLE': 'owner-b',
    })
    with TestClient(app) as client:
        for host, owner, foreign in [('preview.example', 'owner-a', 'owner-b'), ('people.example', 'owner-b', 'owner-a')]:
            headers = {'Host': host, 'X-API-Key': owner}
            assert client.get('/api/content', headers=headers).status_code == 200
            assert client.get('/api/content', headers={'Host': host, 'X-API-Key': foreign}).status_code == 401
        page = client.get('/', headers={'Host': 'preview.example'})
        assert page.status_code == 200 and 'themes/editorial/site.css' in page.text
        assert client.get('/', headers={'Host': 'people.example'}).status_code == 200
