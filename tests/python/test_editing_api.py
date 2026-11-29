from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from pythoncontent.database import MockDatabase
from pythoncontent.main import app
from pythoncontent.mock_data import sample_documents

PATH='/api/biographies/elon-musk'
AUTH={'X-API-Key':'test-edit-key'}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv('PYTHONCONTENT_API_KEY','test-edit-key')
    monkeypatch.setattr(app.state,'database',MockDatabase(documents=sample_documents()))
    with TestClient(app) as client:
        yield client


def current(client):
    response=client.get(PATH)
    assert response.status_code==200
    return response.json(),{**AUTH,'If-Match':response.headers['etag']}


def test_public_get_exposes_current_etag(client):
    first=client.get(PATH)
    assert first.status_code==200
    assert first.headers.get('etag','').startswith('"')
    assert client.get(PATH).headers['etag']==first.headers['etag']
    assert 'test-edit-key' not in first.text


def test_edit_requires_api_key(client):
    before=client.get(PATH).json()
    for headers in ({},{'X-API-Key':'wrong'},{'Authorization':'Bearer wrong'}):
        response=client.patch(PATH,json={'intro':'Unauthorized change'},headers=headers)
        assert response.status_code==401
        assert 'test-edit-key' not in response.text
    assert client.get(PATH).json()==before
    assert client.get('/api/biographies').status_code==401


def test_missing_server_key_disables_edits(client,monkeypatch):
    for value in ('','   '):
        monkeypatch.setenv('PYTHONCONTENT_API_KEY',value)
        assert client.patch(PATH,json={'intro':'New intro'},headers=AUTH).status_code==503


def test_patch_requires_current_etag_and_preserves_other_fields(client):
    before,headers=current(client)
    assert client.patch(PATH,json={'intro':'A new introduction'},headers=AUTH).status_code==428
    edited=client.patch(PATH,json={'intro':'A new introduction'},headers=headers)
    assert edited.status_code==200
    assert edited.json()['intro']=='A new introduction'
    assert edited.json()['facts']==before['facts']
    assert edited.headers['etag']!=headers['If-Match']
    assert 'A new introduction' in client.get('/biography/elon-musk').text
    stale=client.patch(PATH,json={'intro':'Stale text'},headers=headers)
    assert stale.status_code==412
    assert client.get(PATH).json()['intro']=='A new introduction'


def test_patch_validation_leaves_record_unchanged(client):
    before,headers=current(client)
    for payload in ({'name':None},{'intro':''},{'schema_version':2},{'kind':'article'},{'slug':'new-slug'},{'unknown':'field'},{'sections':[]},{'seo':{'title':'Missing description'}}):
        assert client.patch(PATH,json=payload,headers=headers).status_code==422
        assert client.get(PATH).json()==before
    edited=client.patch(PATH,json={'updated':None},headers=headers)
    assert edited.status_code==200 and 'updated' not in edited.json()


def test_full_replace_requires_existing_matching_slug(client):
    data,headers=current(client)
    data['subtitle']='Updated profile subtitle'
    assert client.put(PATH,json=data,headers=headers).status_code==200
    _,headers=current(client)
    data['slug']='another-biography'
    assert client.put(PATH,json=data,headers=headers).status_code==409
    assert client.put('/api/biographies/missing',json={**data,'slug':'missing'},headers=headers).status_code==404


def test_facts_can_be_appended_patched_replaced_and_removed(client):
    data,headers=current(client)
    count=len(data['facts'])
    added=client.post(PATH+'/facts',json={'label':'New fact','value':'Original'},headers=headers)
    assert added.status_code==200
    headers={**AUTH,'If-Match':added.headers['etag']}
    read=client.get(PATH+f'/facts/{count}',headers=AUTH)
    assert read.json()=={'label':'New fact','value':'Original'}
    assert read.headers['etag']==headers['If-Match']
    patched=client.patch(PATH+f'/facts/{count}',json={'value':None,'values':['One','Two']},headers=headers)
    assert patched.status_code==200
    assert patched.json()['facts'][-1]=={'label':'New fact','values':['One','Two']}
    headers={**AUTH,'If-Match':patched.headers['etag']}
    replaced=client.put(PATH+f'/facts/{count}',json={'label':'Replacement','value':'Updated'},headers=headers)
    assert replaced.status_code==200
    headers={**AUTH,'If-Match':replaced.headers['etag']}
    removed=client.delete(PATH+f'/facts/{count}',headers=headers)
    assert removed.status_code==200 and len(removed.json()['facts'])==count
    assert client.get(PATH+'/facts/999',headers=AUTH).status_code==404
    assert client.get(PATH+'/facts/-1',headers=AUTH).status_code==422


@pytest.mark.parametrize('collection',('facts','sections','sources','related','tags','videos','timeline'))
def test_each_collection_has_typed_read_and_replace(client,collection):
    data,headers=current(client)
    response=client.get(PATH+'/'+collection,headers=AUTH)
    assert response.status_code==200 and response.json()==data[collection]
    assert client.put(PATH+'/'+collection,json=data[collection],headers=headers).status_code==200
    _,headers=current(client)
    invalid=client.put(PATH+'/'+collection,json=[{'unsupported':'value'}],headers=headers)
    assert invalid.status_code==422


def test_section_item_edits_keep_document_valid(client):
    data,headers=current(client)
    bad=client.patch(PATH+'/sections/0',json={'id':data['sections'][1]['id']},headers=headers)
    assert bad.status_code==422
    assert client.get(PATH).json()==data
    one=client.put(PATH+'/sections',json=data['sections'][:1],headers=headers)
    assert one.status_code==200
    headers={**AUTH,'If-Match':one.headers['etag']}
    assert client.delete(PATH+'/sections/0',headers=headers).status_code==422


def test_create_and_list_documents(client):
    data,_=current(client)
    data=deepcopy(data)
    data.update(slug='new-biography',name='New Biography')
    response=client.post('/api/biographies',json=data,headers=AUTH)
    assert response.status_code==201
    assert response.headers['location'].endswith('/api/biographies/new-biography')
    assert response.headers['etag']
    assert client.get('/api/biographies/new-biography').json()==response.json()
    assert client.post('/api/biographies',json=data,headers=AUTH).status_code==409
    listing=client.get('/api/biographies',headers=AUTH)
    assert listing.status_code==200
    assert listing.json()['total']==8


def test_openapi_describes_key_security_and_collection_bodies(client):
    schema=client.get('/openapi.json').json()
    security=schema['components']['securitySchemes']
    assert any(value.get('name')=='X-API-Key' for value in security.values())
    assert schema['paths'][PATH.replace('elon-musk','{slug}')]['patch']['security']
    facts=schema['paths']['/api/biographies/{slug}/facts']['put']['requestBody']
    assert 'Fact' in str(facts)


def test_every_management_route_rejects_unauthenticated_requests(client):
    paths=client.get('/openapi.json').json()['paths']
    for path,operations in paths.items():
        if not path.startswith('/api/biographies'):
            continue
        for method in operations:
            if method=='get' and path=='/api/biographies/{slug}':
                continue
            url=path.replace('{slug}','elon-musk').replace('{index}','0')
            response=client.request(method,url,json={} if method in ('put','post','patch') else None)
            assert response.status_code==401,(method,url,response.status_code)


@pytest.mark.parametrize(('collection','item','patch'),[
    ('facts',{'label':'Test fact','value':'Value'},{'label':'Edited fact'}),
    ('sections',{'id':'extra-section','title':'Extra section','paragraphs':['Text']},{'title':'Edited section'}),
    ('sources',{'name':'Test source','url':'https://example.com/source'},{'name':'Edited source'}),
    ('related',{'slug':'test-related','name':'Test Related','category':'Test','subtitle':'Subtitle','summary':'Summary','cover':{'kind':'monogram','initials':'TR','tone':'sage'}},{'name':'Edited related'}),
    ('tags',{'slug':'test-tag','label':'Test tag'},{'label':'Edited tag'}),
    ('videos',{'title':'Test video','description':'Description','youtube_id':'zIwLWfaAg-8'},{'title':'Edited video'}),
    ('timeline',{'year':2020,'title':'Test event','description':'Description'},{'year':2021}),
])
def test_each_collection_can_append_patch_replace_and_delete_item(client,collection,item,patch):
    data,headers=current(client)
    index=len(data[collection])
    base=PATH+'/'+collection
    response=client.post(base,json=item,headers=headers)
    assert response.status_code==200
    headers={**AUTH,'If-Match':response.headers['etag']}
    response=client.patch(base+f'/{index}',json=patch,headers=headers)
    assert response.status_code==200
    assert client.get(base+f'/{index}',headers=AUTH).json()=={**item,**patch}
    headers={**AUTH,'If-Match':response.headers['etag']}
    response=client.put(base+f'/{index}',json=item,headers=headers)
    assert response.status_code==200
    headers={**AUTH,'If-Match':response.headers['etag']}
    response=client.delete(base+f'/{index}',headers=headers)
    assert response.status_code==200
    assert response.json()[collection]==data[collection]


def test_concurrent_change_between_read_and_save_is_rejected(client,monkeypatch):
    data,headers=current(client)
    repository=app.state.database
    original_replace=repository.replace

    def racing_replace(slug,payload,expected_etag):
        concurrent=deepcopy(data)
        concurrent['intro']='Concurrent edit'
        repository.save(concurrent)
        return original_replace(slug,payload,expected_etag)

    monkeypatch.setattr(repository,'replace',racing_replace)
    response=client.patch(PATH,json={'intro':'Overwriting edit'},headers=headers)
    assert response.status_code==412
    assert client.get(PATH).json()['intro']=='Concurrent edit'
