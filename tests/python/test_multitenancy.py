from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from pythoncontent.database import MockDatabase
from pythoncontent.main import app
from pythoncontent.mock_data import sample_documents


def registry_class():
    from pythoncontent.tenancy import TenantRegistry
    return TenantRegistry


def registry():
    return registry_class().from_json('[{"id":"default","name":"Archive A","domains":["a.example","www.a.example"],"api_key_env":"TEST_KEY_A"},{"id":"second","name":"Archive B","domains":["b.example"],"api_key_env":"TEST_KEY_B"}]')


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(app.state,'tenants',registry())
    monkeypatch.setattr(app.state,'database',MockDatabase(documents=sample_documents()))
    monkeypatch.setenv('TEST_KEY_A','key-a')
    monkeypatch.setenv('TEST_KEY_B','key-b')
    with TestClient(app,base_url='http://a.example') as client:
        yield client


def test_domain_alias_normalization_and_unknown_hosts(client):
    for host in ('a.example','www.a.example','A.EXAMPLE:8001','a.example.'):
        page=client.get('/',headers={'Host':host})
        assert page.status_code==200
        assert 'Archive A' in page.text
    for path in ('/','/api/biographies/elon-musk','/health','/static/site.css','/docs'):
        assert client.get(path,headers={'Host':'unknown.example'}).status_code==404
    for host in ('a.example:bad','a.example:65536','a.example, b.example','a.example/path',' a.example'):
        assert client.get('/',headers={'Host':host}).status_code==400
    assert client.get('/',headers=[('Host','a.example'),('Host','b.example')]).status_code==400


def test_unconfigured_forwarded_host_cannot_choose_tenant(client):
    page=client.get('/',headers={'Host':'b.example','X-Forwarded-Host':'a.example'})
    assert page.status_code==200 and 'Archive B' in page.text
    assert 'Elon Musk' not in page.text
    assert client.get('/',headers={'Host':'unknown.example','X-Forwarded-Host':'a.example'}).status_code==404


def test_all_public_catalog_discovery_and_media_reads_are_tenant_scoped(client):
    headers={'Host':'b.example'}
    for path in ('/','/biography','/search?q=Elon','/categories','/tags'):
        response=client.get(path,headers=headers)
        assert response.status_code==200
        assert 'Elon Musk' not in response.text
    for path in ('/biography/elon-musk','/api/biographies/elon-musk','/category/business','/tag/innovation','/bio/occupations/entrepreneur','/biography/elon-musk/video','/biography/elon-musk/timeline','/video/zIwLWfaAg-8'):
        assert client.get(path,headers=headers).status_code==404,path
    assert client.get('/api/biographies',headers={**headers,'X-API-Key':'key-b'}).json()['total']==0


def test_same_slug_separate_content_and_domain_scoped_api_keys(client):
    data=client.get('/api/biographies/elon-musk').json()
    second=deepcopy(data)
    second['name']='Second tenant profile'
    second['intro']='Only tenant B sees this introduction.'
    headers={'Host':'b.example','X-API-Key':'key-b'}
    created=client.post('/api/biographies',json=second,headers=headers)
    assert created.status_code==201
    assert client.get('/api/biographies/elon-musk').json()==data
    assert client.get('/api/biographies/elon-musk',headers={'Host':'b.example'}).json()==created.json()
    assert client.get('/api/biographies',headers={'Host':'b.example','X-API-Key':'key-a'}).status_code==401
    assert client.get('/api/biographies',headers={'X-API-Key':'key-b'}).status_code==401
    edit_headers={**headers,'If-Match':created.headers['etag']}
    response=client.patch('/api/biographies/elon-musk/facts/0',json={'value':'Tenant B birth date'},headers=edit_headers)
    assert response.status_code==200
    assert client.get('/api/biographies/elon-musk').json()==data
    assert 'Only tenant B sees' in client.get('/biography/elon-musk',headers={'Host':'b.example'}).text
    assert 'Second tenant profile' not in client.get('/').text
    assert client.get('/api/biographies',headers={'X-API-Key':'key-a'}).json()['total']==7


def test_unconfigured_tenant_key_never_falls_back_to_default(client,monkeypatch):
    monkeypatch.delenv('TEST_KEY_B')
    monkeypatch.setenv('PYTHONCONTENT_API_KEY','key-a')
    assert client.get('/api/biographies',headers={'Host':'b.example','X-API-Key':'key-a'}).status_code==503
    assert client.get('/',headers={'Host':'b.example'}).status_code==200


def test_tenant_cannot_be_selected_in_body_or_query(client):
    before=client.get('/api/biographies/elon-musk')
    response=client.patch('/api/biographies/elon-musk?tenant=second',json={'tenant_id':'second','intro':'Changed'},headers={'X-API-Key':'key-a','If-Match':before.headers['etag']})
    assert response.status_code==422
    assert client.get('/api/biographies/elon-musk?tenant=second').json()==before.json()


@pytest.mark.parametrize('configuration',[
    'bad json','{}','[]',
    '[{"id":"../bad","name":"Bad","domains":["a.example"]}]',
    '[{"id":"a","name":"Bad","domains":["https://a.example"]}]',
    '[{"id":"a","name":"Bad","domains":["a.example:8001"]}]',
    '[{"id":"a","name":"Bad","domains":["*.example"]}]',
    '[{"id":"a","name":"Bad","domains":["a.example"]},{"id":"a","name":"Other","domains":["b.example"]}]',
    '[{"id":"a","name":"Bad","domains":["A.example"]},{"id":"b","name":"Other","domains":["a.example."]}]',
    '[{"id":"a","name":"Bad","domains":["a.example"],"api_key_env":"SAME_KEY"},{"id":"b","name":"Other","domains":["b.example"],"api_key_env":"SAME_KEY"}]',
])
def test_registry_rejects_ambiguous_or_unsafe_configuration(configuration):
    with pytest.raises(ValueError):
        registry_class().from_json(configuration)


def test_registry_defaults_and_international_domains(monkeypatch):
    monkeypatch.delenv('PYTHONCONTENT_TENANTS',raising=False)
    default=registry_class().from_environment()
    assert default.resolve('localhost:8001').id=='default'
    assert default.resolve('[::1]:8001').id=='default'
    assert default.resolve('127.0.0.1:8001').api_key_env=='PYTHONCONTENT_API_KEY'
    custom=registry_class().from_json('[{"id":"international","name":"International","domains":["bücher.example"]}]')
    assert custom.resolve('xn--bcher-kva.example').api_key_env=='PYTHONCONTENT_API_KEY_INTERNATIONAL'
    monkeypatch.setenv('PYTHONCONTENT_TENANTS','[{"id":"international","name":"International","domains":["bücher.example"]}]')
    assert registry_class().from_environment().resolve('localhost') is None
