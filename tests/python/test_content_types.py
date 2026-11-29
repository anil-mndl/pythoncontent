from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from pythoncontent.database import MockDatabase
from pythoncontent.main import app
from test_content_type_schema import typed_document

AUTH={'X-API-Key':'test-content-key'}


def test_default_type_examples_render_and_preserve_biography_catalog(monkeypatch):
    from pythoncontent.mock_data import sample_documents, sample_type_documents
    biographies = sample_documents()
    examples = sample_type_documents()
    assert len(biographies) == 7
    assert {document['kind'] for document in examples.values()} == {'article', 'product'}
    database = MockDatabase(documents={**biographies, **examples})
    monkeypatch.setattr(app.state, 'database', database)
    assert len(database.list_documents()) == 7
    with TestClient(app) as client:
        for document in examples.values():
            page = client.get(f"/{document['kind']}/{document['slug']}")
            assert page.status_code == 200
            assert document['title'] in page.text


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv('PYTHONCONTENT_API_KEY','test-content-key')
    monkeypatch.setattr(app.state,'database',MockDatabase())
    with TestClient(app) as client:
        yield client


def create(client,kind='article',slug='example'):
    response=client.post('/api/content',json=typed_document(kind,slug),headers=AUTH)
    assert response.status_code==201,response.text
    return response


@pytest.mark.parametrize('kind',['article','product'])
def test_create_render_and_cache_typed_detail(client,kind):
    response=create(client,kind)
    assert response.headers['location']==f'/api/content/{kind}/example'
    document=client.get(f'/api/content/{kind}/example')
    assert document.status_code==200 and document.json()==response.json()
    assert document.headers['etag']==response.headers['etag']
    page=client.get(f'/{kind}/example')
    assert page.status_code==200 and 'Example content' in page.text
    assert '<title>Example SEO</title>' in page.text
    assert page.headers['x-page-cache']=='MISS'
    assert client.get(f'/{kind}/example').headers['x-page-cache']=='HIT'
    assert 'Quick facts' not in page.text and 'Biography views' not in page.text
    if kind=='article':
        assert 'An Author' in page.text and '4 min read' in page.text
    else:
        for text in ('Example Brand','Model One','Weight','1 kg','Portable','129.99','USD'):
            assert text in page.text
    assert client.get('/biography/example').status_code==404
    assert client.get('/biography').status_code==200
    assert 'Example content' not in client.get('/biography').text


def test_same_slug_different_kind_and_wrong_route_isolation(client):
    create(client,'article')
    assert client.get('/product/example').status_code==404
    response=client.post('/api/content',json={**typed_document('product'),'title':'A product'},headers=AUTH)
    assert response.status_code==201
    assert client.get('/article/example').status_code==200
    assert 'A product' in client.get('/product/example').text
    assert client.post('/api/content',json=typed_document(),headers=AUTH).status_code==409
    assert client.get('/anything/example').status_code==404


@pytest.mark.parametrize('kind', ['article', 'product'])
def test_typed_tags_render_without_dead_biography_topic_links(client, kind):
    document = typed_document(kind)
    document['tags'] = [{'slug': 'only-on-this-content', 'label': 'A content-only topic'}]
    response = client.post('/api/content', json=document, headers=AUTH)
    assert response.status_code == 201
    page = client.get(f'/{kind}/example')
    assert page.status_code == 200
    assert 'A content-only topic' in page.text
    assert '/tag/only-on-this-content' not in page.text


def test_generic_edits_require_etag_and_invalidate_cache(client):
    original=create(client)
    path='/api/content/article/example'
    client.get('/article/example')
    assert client.patch(path,json={'title':'Edited'},headers=AUTH).status_code==428
    headers={**AUTH,'If-Match':original.headers['etag']}
    edited=client.patch(path,json={'title':'Edited'},headers=headers)
    assert edited.status_code==200 and edited.json()['title']=='Edited'
    page=client.get('/article/example')
    assert 'Edited' in page.text and page.headers['x-page-cache']=='MISS'
    assert client.patch(path,json={'title':'Stale'},headers=headers).status_code==412
    latest={**AUTH,'If-Match':edited.headers['etag']}
    for patch in ({'kind':'product'},{'slug':'other'},{'schema_version':2},{'template':'secret.html'},{'brand':'Wrong type'}):
        assert client.patch(path,json=patch,headers=latest).status_code==422
    assert client.put(path,json=typed_document('product'),headers=latest).status_code==409
    full={**edited.json(),'intro':'Replaced introduction'}
    assert client.put(path,json=full,headers=latest).status_code==200


def test_api_auth_ownership_and_unknown_types(client):
    assert client.post('/api/content',json=typed_document()).status_code==401
    assert client.post('/api/content',json={**typed_document(),'kind':'unknown'},headers=AUTH).status_code==422
    foreign={**typed_document(),'cover':{'kind':'s3','key':'tenants/other/images/private.jpg','alt':'Private'}}
    assert client.post('/api/content',json=foreign,headers=AUTH).status_code==422
    document=create(client).json()
    document['kind']='product'
    document['slug']='new-product'
    assert client.post('/api/biographies',json=document,headers=AUTH).status_code==422


def test_generic_detail_uses_one_lookup_and_embedded_related(client,monkeypatch):
    document=typed_document()
    document['related']=[{'kind':'product','slug':'not-stored','title':'Embedded product','category':'Technology',
                         'summary':'A snapshot','cover':document['cover']}]
    class OnlyDocument:
        backend='mock'
        calls=[]
        def for_tenant(self,tenant): return self
        def get_content(self,kind,slug):
            self.calls.append((kind,slug))
            return deepcopy(document) if (kind,slug)==('article','example') else None
    store=OnlyDocument()
    monkeypatch.setattr(app.state,'database',store)
    page=client.get('/article/example')
    assert page.status_code==200
    assert store.calls==[('article','example')]
    assert 'Embedded product' in page.text and '/product/not-stored' in page.text


def test_related_images_include_kind_in_identity(client,monkeypatch):
    from pythoncontent.s3_images import S3Images,S3Settings
    monkeypatch.setattr(app.state,'image_storage',S3Images(S3Settings(bucket='test-bucket')))
    document=typed_document()
    document['related']=[{'kind':kind,'slug':'same','title':kind,'category':'Technology','summary':'Snapshot',
                         'cover':{'kind':'s3','key':kind+'.jpg','alt':kind}}
                        for kind in ('article','product')]
    response=client.post('/api/content',json=document,headers=AUTH)
    assert response.status_code==201
    page=client.get('/article/example')
    for kind in ('article','product'):
        path=f'/media/content/article/example/related/{kind}/same'
        assert path+'?variant=card' in page.text
        response=client.get(path,follow_redirects=False)
        assert response.status_code==307
        assert response.headers['location']==f'https://s3.us-east-1.amazonaws.com/test-bucket/{kind}.jpg'


def test_article_product_and_biography_share_tenant_scoping(client,monkeypatch):
    from pythoncontent.tenancy import TenantRegistry
    monkeypatch.setattr(app.state,'tenants',TenantRegistry.from_json(
        '[{"id":"default","name":"A","domains":["testserver"]},'
        '{"id":"other","name":"B","domains":["b.example"]}]'))
    monkeypatch.setenv('PYTHONCONTENT_API_KEY_OTHER','other-key')
    create(client)
    other={'Host':'b.example'}
    assert client.get('/article/example',headers=other).status_code==404
    assert client.get('/api/content/article/example',headers=other).status_code==404
    response=client.post('/api/content',json={**typed_document(),'title':'Tenant B'},headers={**other,'X-API-Key':'other-key'})
    assert response.status_code==201
    assert 'Tenant B' in client.get('/article/example',headers=other).text
    assert 'Tenant B' not in client.get('/article/example').text
