from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from pythoncontent.database import MockDatabase
from pythoncontent.main import app
from pythoncontent.mock_data import sample_documents
from pythoncontent.tenancy import TenantRegistry


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(app.state, 'database', MockDatabase(documents=sample_documents()))
    monkeypatch.setenv('API_KEY', 'cache-test-key')
    with TestClient(app) as client:
        yield client


def test_cached_biography_returns_complete_bytes_without_repository_lookup(client,monkeypatch):
    first=client.get('/biography/elon-musk')
    assert first.headers.get('X-Page-Cache')=='MISS'

    def forbidden_lookup(*args,**kwargs):
        raise AssertionError('A cached page must not load or rebuild the document')

    monkeypatch.setattr(app.state.database,'get_by_slug',forbidden_lookup)
    second=client.get('/biography/elon-musk')
    assert second.headers['X-Page-Cache']=='HIT'
    assert second.content==first.content
    assert second.headers['content-type']==first.headers['content-type']
    assert second.headers['content-length']==first.headers['content-length']


def test_cached_catalog_skips_count_and_content_queries(client,monkeypatch):
    assert client.get('/').headers.get('X-Page-Cache')=='MISS'
    def forbidden(*args,**kwargs):
        raise AssertionError('Cache hit must not query the catalog')
    monkeypatch.setattr(app.state.database,'browse',forbidden)
    monkeypatch.setattr(app.state.database,'category_counts',forbidden)
    assert client.get('/').headers['X-Page-Cache']=='HIT'


@pytest.mark.parametrize('path',[
    '/', '/biography', '/search?q=Elon', '/categories', '/category/business',
    '/tags', '/tag/music', '/bio/occupations/entrepreneur', '/biography/elon-musk',
    '/biography/elon-musk/video', '/biography/elon-musk/timeline', '/video/zIwLWfaAg-8',
    '/about', '/contact?subject=Elon', '/static/terms-of-use', '/static/privacy-policy',
])
def test_public_html_page_is_reused(client,path):
    first=client.get(path)
    assert first.status_code==200
    assert first.headers.get('X-Page-Cache')=='MISS'
    second=client.get(path)
    assert second.headers['X-Page-Cache']=='HIT'
    assert second.content==first.content


def test_search_and_pagination_query_strings_have_independent_pages(client):
    for path in ('/search?q=Elon','/search?q=Stevie','/biography?page=1','/biography?page=2','/search?q=Elon&sort=name_desc','/search?sort=name_desc&q=Elon'):
        first=client.get(path)
        assert first.status_code==200
        assert first.headers.get('X-Page-Cache')=='MISS'
        assert client.get(path).headers['X-Page-Cache']=='HIT'
    assert 'data-biography="Stevie Wonder"' not in client.get('/search?q=Elon').text
    assert 'data-biography="Elon Musk"' not in client.get('/search?q=Stevie').text


def configure_two_tenants(monkeypatch):
    monkeypatch.setattr(app.state,'tenants',TenantRegistry.from_json('[{"id":"default","name":"Archive A","domains":["a.example","www.a.example"],"api_key_env":"KEY_A"},{"id":"other","name":"Archive B","domains":["b.example"],"api_key_env":"KEY_B"}]'))
    monkeypatch.setenv('KEY_A','key-a')
    monkeypatch.setenv('KEY_B','key-b')


def test_domains_tenants_ports_and_schemes_keep_separate_response_entries(client,monkeypatch):
    configure_two_tenants(monkeypatch)
    for host in ('a.example','www.a.example','a.example:8001','b.example'):
        headers={'Host':host}
        first=client.get('/',headers=headers)
        assert first.headers.get('X-Page-Cache')=='MISS'
        second=client.get('/',headers=headers)
        assert second.headers['X-Page-Cache']=='HIT'
        assert second.content==first.content
        assert ('Elon Musk' in second.text)==(host!='b.example')
        assert f'http://{host}/biography' in second.text
    https=client.get('https://a.example/')
    assert https.headers['X-Page-Cache']=='MISS'
    assert 'https://a.example/biography' in https.text
    assert client.get('https://a.example/').headers['X-Page-Cache']=='HIT'
    assert client.get('/',headers={'Host':'unknown.example'}).status_code==404


def test_successful_edit_invalidates_dependent_pages_and_aliases_only(client,monkeypatch):
    configure_two_tenants(monkeypatch)
    urls=['/','/biography/elon-musk','/search?q=Elon','/biography/elon-musk/timeline']
    preserved=['/about','/contact','/categories','/search?q=Stevie','/category/music']
    for host in ('a.example','www.a.example'):
        for url in urls:
            assert client.get(url,headers={'Host':host}).headers.get('X-Page-Cache')=='MISS'
            assert client.get(url,headers={'Host':host}).headers['X-Page-Cache']=='HIT'
        for url in preserved:
            assert client.get(url,headers={'Host':host}).headers['X-Page-Cache']=='MISS'
    assert client.get('/',headers={'Host':'b.example'}).headers['X-Page-Cache']=='MISS'
    current=client.get('/api/biographies/elon-musk',headers={'Host':'a.example'})
    edit=client.patch('/api/biographies/elon-musk',json={'name':'Elon Updated','intro':'Fresh biography text'},headers={'Host':'a.example','X-API-Key':'key-a','If-Match':current.headers['etag']})
    assert edit.status_code==200
    for host in ('a.example','www.a.example'):
        for url in urls:
            response=client.get(url,headers={'Host':host})
            assert response.headers['X-Page-Cache']=='MISS'
        assert 'Elon Updated' in client.get('/biography/elon-musk',headers={'Host':host}).text
        for url in preserved:
            assert client.get(url,headers={'Host':host}).headers['X-Page-Cache']=='HIT',url
    assert client.get('/',headers={'Host':'b.example'}).headers['X-Page-Cache']=='HIT'


def test_creation_and_collection_edits_invalidate_pages(client):
    assert client.get('/').headers.get('X-Page-Cache')=='MISS'
    current=client.get('/api/biographies/elon-musk')
    data=deepcopy(current.json())
    data.update(slug='cached-new-profile',name='Cached New Profile')
    created=client.post('/api/biographies',json=data,headers={'X-API-Key':'cache-test-key'})
    assert created.status_code==201
    index=client.get('/')
    assert index.headers['X-Page-Cache']=='MISS' and 'Cached New Profile' in index.text
    assert client.get('/biography/elon-musk').headers['X-Page-Cache']=='MISS'
    edit=client.patch('/api/biographies/elon-musk/facts/0',json={'value':'New cached fact value'},headers={'X-API-Key':'cache-test-key','If-Match':current.headers['etag']})
    assert edit.status_code==200
    profile=client.get('/biography/elon-musk')
    assert profile.headers['X-Page-Cache']=='MISS' and 'New cached fact value' in profile.text
    assert client.get('/').headers['X-Page-Cache']=='MISS'


def test_failed_writes_leave_valid_cached_page_in_place(client):
    assert client.get('/biography/elon-musk').headers.get('X-Page-Cache')=='MISS'
    current=client.get('/api/biographies/elon-musk')
    for payload,headers,status in [
        ({'intro':'Changed'}, {},401),
        ({'intro':'Changed'}, {'X-API-Key':'cache-test-key'},428),
        ({'intro':'Changed'}, {'X-API-Key':'cache-test-key','If-Match':'"stale"'},412),
        ({'intro':''}, {'X-API-Key':'cache-test-key','If-Match':current.headers['etag']},422),
    ]:
        assert client.patch('/api/biographies/elon-musk',json=payload,headers=headers).status_code==status
        assert client.get('/biography/elon-musk').headers['X-Page-Cache']=='HIT'


@pytest.mark.parametrize('headers',[
    {'Cookie':'session=example'}, {'Authorization':'Bearer example'}, {'X-API-Key':'example'},
    {'Cache-Control':'no-cache'}, {'Cache-Control':'no-store'}, {'Cache-Control':'max-age=0'},
    {'Pragma':'no-cache'},
])
def test_credential_and_explicit_cache_bypass_does_not_replace_entry(client,headers,monkeypatch):
    first=client.get('/biography/elon-musk')
    assert first.headers.get('X-Page-Cache')=='MISS'
    assert client.get('/biography/elon-musk',headers=headers).headers['X-Page-Cache']=='BYPASS'
    def forbidden(*args,**kwargs):
        raise AssertionError('Bypass must leave the original cached page available')
    monkeypatch.setattr(app.state.database,'get_by_slug',forbidden)
    assert client.get('/biography/elon-musk').headers['X-Page-Cache']=='HIT'


@pytest.mark.parametrize('cookies', [
    '__cf_bm=edge-token', 'cf_clearance=edge-token',
    '__cf_bm=edge-token; cf_clearance=clearance-token',
])
def test_edge_cookies_allow_public_page_cache_hits(client, cookies, monkeypatch):
    first = client.get('/biography/elon-musk', headers={'Cookie': cookies})
    assert first.headers['X-Page-Cache'] == 'MISS'
    def forbidden(*args, **kwargs):
        raise AssertionError('Edge cookies must not force another database read')
    monkeypatch.setattr(app.state.database, 'get_by_slug', forbidden)
    second = client.get('/biography/elon-musk', headers={'Cookie': cookies})
    assert second.headers['X-Page-Cache'] == 'HIT'
    assert second.content == first.content


@pytest.mark.parametrize('cookies', [
    '__cf_bm=edge-token; session=private',
    '__cf_bm=edge-token; preferences=private',
    '__cf_bm=edge-token; malformed',
    '__cf_bm="edge-token"',
])
def test_unknown_or_malformed_cookies_still_bypass(client, cookies):
    assert client.get('/biography/elon-musk', headers={'Cookie': cookies}).headers['X-Page-Cache'] == 'BYPASS'


def test_errors_redirects_json_docs_and_static_assets_are_never_hits(client):
    with TestClient(app,follow_redirects=False) as client:
        for path in ('/biography/missing','/search?q=Elon&page=999','/search?page=-1','/category','/?q=Elon','/health','/api/biographies/elon-musk','/docs','/openapi.json','/static/site.css','/static/contact.js'):
            first=client.get(path)
            second=client.get(path)
            assert first.status_code==second.status_code
            assert second.headers.get('X-Page-Cache')!='HIT',path


def test_cache_expiry_and_disabled_cache_rebuild_pages(client,monkeypatch):
    from pythoncontent.page_cache import PageCache
    now=[0]
    monkeypatch.setattr(app.state,'page_cache',PageCache(ttl_seconds=3,stale_seconds=0,clock=lambda:now[0]))
    assert client.get('/biography/elon-musk').headers['X-Page-Cache']=='MISS'
    assert client.get('/biography/elon-musk').headers['X-Page-Cache']=='HIT'
    now[0]=3
    assert client.get('/biography/elon-musk').headers['X-Page-Cache']=='MISS'
    monkeypatch.setattr(app.state,'page_cache',PageCache(ttl_seconds=0))
    assert client.get('/biography/elon-musk').headers['X-Page-Cache']=='BYPASS'
    assert client.get('/biography/elon-musk').headers['X-Page-Cache']=='BYPASS'
