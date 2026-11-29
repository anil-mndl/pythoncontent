"""HTTP image behavior with fake S3; no cloud requests."""
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from pythoncontent.content_versions import ContentPreconditionFailed
from pythoncontent.database import MockDatabase
from pythoncontent.main import app
from pythoncontent.mock_data import sample_documents

PATH = '/api/biographies/elon-musk'
AUTH = {'X-API-Key': 'test-edit-key'}


class FakeS3:
    def __init__(self):
        self.puts = []
        self.deletes = []
        self.signs = []

    def put_object(self, **kwargs):
        self.puts.append(kwargs)

    def delete_object(self, **kwargs):
        self.deletes.append(kwargs)

    def generate_presigned_url(self, operation, **kwargs):
        self.signs.append(kwargs)
        raise AssertionError('Media routes must not sign URLs')


@pytest.fixture
def client(monkeypatch):
    from pythoncontent.s3_images import S3Images, S3Settings
    monkeypatch.setenv('PYTHONCONTENT_API_KEY', 'test-edit-key')
    monkeypatch.setattr(app.state, 'database', MockDatabase(documents=sample_documents()))
    s3 = FakeS3()
    monkeypatch.setattr(app.state, 'image_storage', S3Images(S3Settings(bucket='test-bucket'), client=s3))
    with TestClient(app) as client:
        client.s3 = s3
        yield client


def headers(client):
    return {**AUTH, 'If-Match': client.get(PATH).headers['etag']}


def png():
    buffer = BytesIO()
    Image.new('RGB', (32, 24), 'green').save(buffer, 'PNG')
    return buffer.getvalue()


def upload(client, **kwargs):
    return client.post(PATH+'/images/upload?alt=Portrait&caption=A+portrait', content=png(),
                       headers={**headers(client),'Content-Type':'image/png'}, **kwargs)


def test_upload_updates_document_and_invalidates_pages(client):
    assert client.get('/biography/elon-musk').headers['x-page-cache'] == 'MISS'
    assert client.get('/biography/elon-musk').headers['x-page-cache'] == 'HIT'
    old = client.get(PATH).headers['etag']
    result = upload(client)
    assert result.status_code == 200, result.text
    data = result.json()
    item = data['images'][0]
    assert data['cover'] == item['image']
    assert item['caption'] == 'A portrait' and item['width'] == 32 and item['height'] == 24
    assert item['image']['key'].startswith('tenants/default/images/elon-musk/')
    assert result.headers['etag'] != old and len(client.s3.puts) == 3
    detail = client.get('/biography/elon-musk')
    assert detail.headers['x-page-cache'] == 'MISS'
    assert '/media/biographies/elon-musk/cover?variant=detail' in detail.text
    assert 'signature=' not in detail.text
    index = client.get('/')
    assert '/media/biographies/elon-musk/cover?variant=card' in index.text
    gallery = client.get('/biography/elon-musk/images')
    assert gallery.status_code == 200 and 'A portrait' in gallery.text
    assert f'/media/biographies/elon-musk/images/{item["id"]}?variant=detail' in gallery.text
    assert client.get('/biography/elon-musk/images').headers['x-page-cache'] == 'HIT'


def test_media_redirects_to_stable_public_urls_without_signing(client):
    document = upload(client).json()
    first = client.get('/media/biographies/elon-musk/cover?variant=card', follow_redirects=False)
    second = client.get('/media/biographies/elon-musk/cover?variant=card', follow_redirects=False)
    assert first.status_code == second.status_code == 307
    assert first.headers['location'] == second.headers['location']
    assert first.headers['location'] == 'https://s3.us-east-1.amazonaws.com/test-bucket/' + document['cover']['variants']['card']
    assert '?' not in first.headers['location']
    assert first.headers['cache-control'] == 'private, no-store'
    assert first.headers.get('x-page-cache') != 'HIT'
    assert not client.s3.signs


@pytest.mark.parametrize('auth,expected', [({},401), (AUTH,428), ({**AUTH,'If-Match':'"old"'},412)])
def test_upload_preconditions_before_aws(client, auth, expected):
    result = client.post(PATH+'/images/upload?alt=Portrait', content=png(), headers=auth)
    assert result.status_code == expected
    assert not client.s3.puts


@pytest.mark.parametrize('body,mime,expected', [(b'bad','image/png',422),(b'<svg/>','image/svg+xml',415)])
def test_upload_rejects_invalid_image(client, body, mime, expected):
    result = client.post(PATH+'/images/upload?alt=Portrait', content=body,
                         headers={**headers(client),'Content-Type':mime})
    assert result.status_code == expected and not client.s3.puts


def test_request_stream_size_is_bounded(client, monkeypatch):
    from pythoncontent.s3_images import S3Images, S3Settings
    monkeypatch.setattr(app.state, 'image_storage', S3Images(S3Settings(bucket='test-bucket',max_upload_bytes=8),client=client.s3))
    response = upload(client)
    assert response.status_code == 413 and not client.s3.puts


def test_failed_atomic_save_removes_uploaded_objects(client, monkeypatch):
    before = client.get(PATH).json()
    def fail(*args, **kwargs):
        raise ContentPreconditionFailed()
    monkeypatch.setattr(app.state.database, 'replace', fail)
    response = upload(client)
    assert response.status_code == 412
    assert len(client.s3.deletes) == 3
    assert client.get(PATH).json() == before


def test_collection_edit_checks_cover_gallery_and_related_ownership(client):
    bad = {'kind':'s3','key':'tenants/other/images/portrait.jpg','alt':'Portrait'}
    for patch in ({'cover':bad}, {'images':[{'id':'portrait','image':bad}]},
                  {'related':[{**client.get(PATH).json()['related'][0],'cover':bad}]}):
        response = client.patch(PATH,json=patch,headers=headers(client))
        assert response.status_code == 422
    item = {'id':'portrait','image':{'kind':'s3','key':'elon-musk_22.jpg','alt':'Portrait'}}
    added = client.post(PATH+'/images',json=item,headers=headers(client))
    assert added.status_code == 200
    listed = client.get(PATH+'/images',headers=AUTH)
    assert listed.json() == [item]
    removed = client.delete(PATH+'/images/0',headers=headers(client))
    assert removed.status_code == 200 and removed.json()['images'] == []
    assert not client.s3.deletes


def test_related_snapshot_reads_parent_even_when_target_missing(client):
    data = client.get(PATH).json()
    related = {**data['related'][0], 'slug':'absent-biography',
               'cover':{'kind':'s3','key':'snapshot_1.jpg','alt':'Snapshot'}}
    assert client.patch(PATH,json={'related':[related]},headers=headers(client)).status_code == 200
    page = client.get('/biography/elon-musk')
    assert '/media/biographies/elon-musk/related/absent-biography?variant=card' in page.text
    response = client.get('/media/biographies/elon-musk/related/absent-biography',follow_redirects=False)
    assert response.status_code == 307
    assert response.headers['location'] == 'https://s3.us-east-1.amazonaws.com/test-bucket/snapshot_1.jpg'
    assert not client.s3.signs


def test_empty_gallery_missing_media_and_disabled_storage(client, monkeypatch):
    from pythoncontent.s3_images import S3Images, S3Settings
    assert 'No images yet' in client.get('/biography/elon-musk/images').text
    assert client.get('/biography/missing/images').status_code == 404
    assert client.get('/media/biographies/elon-musk/cover').status_code == 404
    monkeypatch.setattr(app.state, 'image_storage', S3Images(S3Settings()))
    assert upload(client).status_code == 503


def test_gallery_escapes_text_and_cover_is_optional(client):
    result = client.post(PATH+'/images/upload?alt=%3Cscript%3E&caption=%3Cb%3EPhoto%3C%2Fb%3E&use_as_cover=false',
                         content=png(),headers={**headers(client),'Content-Type':'image/png'})
    assert result.status_code == 200
    assert result.json()['cover']['kind'] == 'monogram'
    page = client.get('/biography/elon-musk/images')
    assert '&lt;script&gt;' in page.text and '&lt;b&gt;Photo&lt;/b&gt;' in page.text
    assert '<b>Photo</b>' not in page.text


def test_cloud_failures_are_generic_and_preserve_document(client, monkeypatch):
    before = client.get(PATH).json()
    def fail(**kwargs):
        raise RuntimeError('private-bucket-secret-request-details')
    monkeypatch.setattr(client.s3,'put_object',fail)
    response = upload(client)
    assert response.status_code == 502
    assert 'private-bucket-secret' not in response.text
    assert client.get(PATH).json() == before
    assert len(client.s3.deletes) == 1


def test_upload_and_media_are_scoped_to_domain(client, monkeypatch):
    from pythoncontent.tenancy import TenantRegistry
    monkeypatch.setattr(app.state,'tenants',TenantRegistry.from_json(
        '[{"id":"default","name":"Biog","domains":["testserver"]},'
        '{"id":"people","name":"People","domains":["people.example"]}]'))
    monkeypatch.setenv('PYTHONCONTENT_API_KEY_PEOPLE','people-key')
    other = {'Host':'people.example'}
    for path in ('/biography/elon-musk/images','/media/biographies/elon-musk/cover',
                 '/media/biographies/elon-musk/images/portrait'):
        assert client.get(path,headers=other).status_code == 404
    doc = client.get(PATH).json()
    created = client.post('/api/biographies',json=doc,headers={**other,'X-API-Key':'people-key'})
    assert created.status_code == 201
    other_headers = {**other,'X-API-Key':'people-key','If-Match':created.headers['etag']}
    bad = {'kind':'s3','key':'legacy_1.jpg','alt':'Legacy'}
    assert client.patch(PATH,json={'cover':bad},headers=other_headers).status_code == 422
    result = client.post(PATH+'/images/upload?alt=People',content=png(),
                         headers={**other_headers,'Content-Type':'image/png'})
    assert result.status_code == 200
    assert result.json()['cover']['key'].startswith('tenants/people/images/')
    assert client.get(PATH).json()['images'] == []
    assert client.get('/media/biographies/elon-musk/cover',headers=other,follow_redirects=False).status_code == 307
    # Even a malformed ownership reference introduced by direct repository code
    # must never redirect to another tenant's object.
    corrupted = result.json()
    corrupted['cover']['key'] = 'tenants/default/images/private.jpg'
    app.state.database.for_tenant('people').save(corrupted)
    before = len(client.s3.signs)
    assert client.get('/media/biographies/elon-musk/cover',headers=other).status_code == 404
    assert len(client.s3.signs) == before


def test_json_create_rejects_foreign_variant_key(client):
    doc = client.get(PATH).json()
    doc['slug'] = 'new-profile'
    doc['cover'] = {'kind':'s3','key':'tenants/default/images/original.jpg','alt':'Portrait',
                    'variants':{'card':'tenants/other/images/card.webp'}}
    assert client.post('/api/biographies',json=doc,headers=AUTH).status_code == 422
    assert client.get('/api/biographies/new-profile').status_code == 404


def test_stream_limit_without_content_length(client, monkeypatch):
    from pythoncontent.s3_images import S3Images, S3Settings
    monkeypatch.setattr(app.state,'image_storage',S3Images(S3Settings(bucket='test-bucket',max_upload_bytes=8),client=client.s3))
    def chunks():
        yield b'12345678'
        yield b'9'
    response = client.post(PATH+'/images/upload?alt=Portrait',content=chunks(),
                           headers={**headers(client),'Content-Type':'image/png'})
    assert response.status_code == 413 and not client.s3.puts
