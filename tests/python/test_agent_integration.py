"""Agent lifecycle exercised against the complete FastAPI application."""

import pytest
from fastapi.testclient import TestClient

from pythoncontent.agent_keys import InMemoryAgentKeyStore
from pythoncontent.database import MockDatabase
from pythoncontent.main import app
from test_content_type_schema import typed_document

OWNER = {'X-API-Key': 'integration-owner'}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv('PYTHONCONTENT_API_KEY', 'integration-owner')
    monkeypatch.setattr(app.state, 'database', MockDatabase())
    monkeypatch.setattr(app.state, 'agent_keys', InMemoryAgentKeyStore(), raising=False)
    with TestClient(app) as client:
        yield client


def issue(client, scopes):
    response = client.post('/api/agent-keys', json={'name': 'Integration agent', 'scopes': scopes}, headers=OWNER)
    assert response.status_code == 201, response.text
    return response.json(), {'Authorization': 'Bearer ' + response.json()['secret']}


def test_agent_can_create_list_edit_and_delete_with_cache_invalidation(client):
    key, headers = issue(client, ['content:read','content:create','content:update','content:delete'])
    created = client.post('/api/content', json=typed_document(), headers=headers)
    assert created.status_code == 201
    assert client.get('/api/content', headers=headers).json()['total'] == 1
    assert client.get('/article/example').status_code == 200
    edited = client.patch('/api/content/article/example', json={'title': 'Agent edit'},
                          headers={**headers, 'If-Match': created.headers['etag']})
    assert edited.status_code == 200
    assert 'Agent edit' in client.get('/article/example').text
    path = '/api/content/article/example'
    assert client.delete(path, headers=headers).status_code == 428
    assert client.delete(path, headers={**headers, 'If-Match': created.headers['etag']}).status_code == 412
    assert client.delete(path, headers={**headers, 'If-Match': edited.headers['etag']}).status_code == 204
    assert client.get('/article/example').status_code == 404
    assert client.get(path).status_code == 404
    assert client.get('/api/content', headers=headers).json()['total'] == 0


def test_scope_revocation_rotation_and_owner_boundary(client):
    key, headers = issue(client, ['content:read'])
    assert client.get('/api/agent/instructions', headers=headers).status_code == 200
    assert client.post('/api/content', json=typed_document(), headers=headers).status_code == 403
    assert client.post('/api/agent-keys', json={'name':'Escalate','scopes':['content:delete']}, headers=headers).status_code == 401
    metadata = client.get('/api/agent-keys', headers=OWNER)
    assert metadata.status_code == 200 and 'secret' not in metadata.text and 'hash' not in metadata.text
    rotated = client.post(f"/api/agent-keys/{key['id']}/rotate", headers=OWNER)
    assert rotated.status_code == 200
    assert client.get('/api/content', headers=headers).status_code == 401
    new_headers = {'X-API-Key': rotated.json()['secret']}
    assert client.get('/api/content', headers=new_headers).status_code == 200
    assert client.delete(f"/api/agent-keys/{key['id']}", headers=OWNER).status_code == 204
    assert client.get('/api/content', headers=new_headers).status_code == 401
    assert client.get('/api/content').status_code == 401
    assert client.get('/agents.txt').status_code == 200
