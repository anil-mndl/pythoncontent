"""Complete request isolation across separate site runtimes and themes."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from pythoncontent.agent_keys import InMemoryAgentKeyStore
from pythoncontent.database import MockDatabase
from pythoncontent.mock_data import sample_documents
from pythoncontent.tenancy import TenantRegistry


@pytest.fixture
def sites(monkeypatch):
    from pythoncontent import main
    monkeypatch.setenv('PYTHONCONTENT_API_KEY', 'owner-a')
    monkeypatch.setenv('PYTHONCONTENT_API_KEY_PEOPLE', 'owner-b')
    tenants = TenantRegistry.from_json('[{"id":"default","name":"Site A","domains":["a.example","alias-a.example"]},'
        '{"id":"people","name":"Site B","domains":["b.example"]}]')
    source = next(item for item in sample_documents().values() if item['slug']=='elon-musk')
    first, second = deepcopy(source), deepcopy(source)
    first['name'], second['name'] = 'Database A person', 'Database B person'
    entries = {
        'default': SimpleNamespace(tenant=tenants.tenants[0], database=MockDatabase(documents={1:first}),
                                  agent_keys=InMemoryAgentKeyStore(), theme='editorial', engine=None),
        'people': SimpleNamespace(tenant=tenants.tenants[1], database=MockDatabase(documents={1:second},tenant_id='people'),
                                 agent_keys=InMemoryAgentKeyStore(), theme='modern', engine=None),
    }
    registry = SimpleNamespace(get=lambda site_id: entries[site_id], close=lambda: None)
    app = main.create_app(tenants=tenants, site_runtimes=registry)
    with TestClient(app) as client:
        yield client, app, entries


def headers(host, key=None, etag=None):
    result={'Host':host}
    if key: result['X-API-Key']=key
    if etag: result['If-Match']=etag
    return result


def test_domains_select_separate_content_themes_and_caches(sites):
    client, app, entries = sites
    for host, text, theme in [('a.example','Database A person','editorial'),('b.example','Database B person','modern')]:
        first=client.get('/biography/elon-musk',headers=headers(host))
        assert first.status_code==200 and text in first.text
        assert f'themes/{theme}/site.css' in first.text
        assert first.headers['x-page-cache']=='MISS'
        assert client.get('/biography/elon-musk',headers=headers(host)).headers['x-page-cache']=='HIT'
    overridden=client.get('/biography/elon-musk?theme=modern',headers={**headers('a.example'),'X-Forwarded-Host':'b.example'})
    assert 'Database A person' in overridden.text and 'themes/editorial/site.css' in overridden.text


def test_writes_and_alias_cache_invalidation_stay_on_selected_database(sites):
    client, app, entries = sites
    path='/api/content/biography/elon-musk'
    for host in ('a.example','alias-a.example','b.example'):
        client.get('/biography/elon-musk',headers=headers(host))
    current=client.get(path,headers=headers('a.example'))
    edited=client.patch(path,json={'name':'Updated A'},headers=headers('a.example','owner-a',current.headers['etag']))
    assert edited.status_code==200
    assert client.get('/biography/elon-musk',headers=headers('alias-a.example')).headers['x-page-cache']=='MISS'
    other=client.get('/biography/elon-musk',headers=headers('b.example'))
    assert other.headers['x-page-cache']=='HIT' and 'Database B person' in other.text and 'Updated A' not in other.text
    assert entries['people'].database.get_by_slug('elon-musk')['name']=='Database B person'


def test_agent_key_management_is_database_local(sites):
    client, app, entries = sites
    issued=client.post('/api/agent-keys',json={'name':'Site A reader','scopes':['content:read']},headers=headers('a.example','owner-a'))
    assert issued.status_code==201
    key=issued.json()['secret']
    assert client.get('/api/content',headers=headers('a.example',key)).status_code==200
    assert client.get('/api/content',headers=headers('b.example',key)).status_code==401
    assert client.get('/api/agent-keys',headers=headers('b.example','owner-a')).status_code==401
    assert client.get('/api/agent-keys',headers=headers('b.example','owner-b')).json()==[]
    assert len(entries['default'].agent_keys.list('default'))==1
    assert entries['people'].agent_keys.list('people')==[]


def test_one_database_outage_does_not_expose_errors_or_break_other_site(sites,monkeypatch):
    client, app, entries = sites
    def unavailable(*args,**kwargs):
        raise OperationalError('private connection details',{},Exception('private database password'))
    monkeypatch.setattr(entries['default'].database,'get_by_slug',unavailable)
    monkeypatch.setattr(entries['default'].database,'ping',unavailable)
    failure=client.get('/biography/elon-musk',headers=headers('a.example'))
    assert failure.status_code==503
    assert 'password' not in failure.text and 'private' not in failure.text
    assert client.get('/health',headers=headers('a.example')).status_code==503
    assert client.get('/biography/elon-musk',headers=headers('b.example')).status_code==200
    assert client.get('/health',headers=headers('b.example')).status_code==200


def test_simultaneous_domains_never_change_global_database(sites):
    client, app, entries = sites
    def read(host):
        return client.get('/api/content/biography/elon-musk',headers=headers(host)).json()['name']
    hosts=['a.example','b.example']*10
    with ThreadPoolExecutor(max_workers=6) as pool:
        values=list(pool.map(read,hosts))
    assert values==['Database A person' if host=='a.example' else 'Database B person' for host in hosts]


def test_theme_identity_is_part_of_page_cache_key(sites):
    client, app, entries = sites
    first=client.get('/biography/elon-musk',headers=headers('a.example'))
    assert 'themes/editorial/site.css' in first.text
    entries['default'].theme='modern'
    second=client.get('/biography/elon-musk',headers=headers('a.example'))
    assert second.headers['x-page-cache']=='MISS'
    assert 'themes/modern/site.css' in second.text


def test_owner_auth_uses_validated_startup_values_not_mutable_process_environment(sites,monkeypatch):
    client, app, entries = sites
    monkeypatch.setenv('PYTHONCONTENT_API_KEY', 'a-shared-process-secret')
    monkeypatch.setenv('PYTHONCONTENT_API_KEY_PEOPLE', 'a-shared-process-secret')
    assert client.get('/api/agent-keys',headers=headers('a.example','owner-a')).status_code==200
    assert client.get('/api/agent-keys',headers=headers('b.example','owner-b')).status_code==200
    assert client.get('/api/agent-keys',headers=headers('a.example','a-shared-process-secret')).status_code==401


def test_explicit_application_settings_bind_owner_keys(sites):
    from pythoncontent.main import create_app
    _, app, entries = sites
    registry=SimpleNamespace(get=lambda site_id:entries[site_id],close=lambda:None)
    isolated=create_app(tenants=app.state.tenants,site_runtimes=registry,environ={
        'PYTHONCONTENT_DATABASE_BACKEND':'mock','PYTHONCONTENT_API_KEY':'configured-a',
        'PYTHONCONTENT_API_KEY_PEOPLE':'configured-b'})
    with TestClient(isolated) as client:
        assert client.get('/api/agent-keys',headers=headers('a.example','configured-a')).status_code==200
        assert client.get('/api/agent-keys',headers=headers('a.example','owner-a')).status_code==401
