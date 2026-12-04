from fastapi.testclient import TestClient
import pytest

from pythoncontent.agent_keys import InMemoryAgentKeyStore
from pythoncontent.database import MockDatabase
from pythoncontent.main import create_app
from test_link_discovery import document


CANDIDATES = '/api/content/link-candidates'
VALIDATE = '/api/content/validate-links'
OWNER = {'Authorization': 'Bearer alpha-owner'}


@pytest.fixture
def client():
    app = create_app(environ={'DATABASE_BACKEND': 'mock', 'API_KEY_ALPHA': 'alpha-owner', 'API_KEY_BETA': 'beta-owner',
        'TENANTS': '[{"id":"alpha","name":"Alpha","domains":["alpha.test","preview.alpha.test"]},{"id":"beta","name":"Beta","domains":["beta.test"]}]'})
    app.state.database = MockDatabase()
    app.state.agent_keys = InMemoryAgentKeyStore()
    app.state.database.for_tenant('alpha').save(document('biography', 'warren-buffett', 'Warren Edward Buffett'))
    app.state.database.for_tenant('beta').save(document('article', 'beta-secret', 'Private to Beta'))
    with TestClient(app, base_url='https://alpha.test') as c:
        yield c, app


def test_discovery_post_requires_read_scope_and_is_not_a_content_write(client):
    c, app = client
    read = app.state.agent_keys.issue('alpha', 'Reader', ['content:read'])
    write = app.state.agent_keys.issue('alpha', 'Writer', ['content:create', 'content:update'])
    for endpoint, payload in [(CANDIDATES, {'queries': ['Warren Buffett']}), (VALIDATE, {'targets': []})]:
        unauthenticated = c.post(endpoint, json=payload)
        assert unauthenticated.status_code == 401
        assert unauthenticated.headers['cache-control'] == 'no-store'
        assert c.post(endpoint, json=payload, headers={'X-API-Key': write.secret}).status_code == 403
        response = c.post(endpoint, json=payload, headers={'X-API-Key': read.secret})
        assert response.status_code == 200, response.text
        assert response.headers['cache-control'] == 'no-store'
        assert c.post(endpoint, json=payload, headers={'Host': 'beta.test', 'X-API-Key': read.secret}).status_code == 401
    app.state.agent_keys.revoke('alpha', read.id)
    assert c.post(CANDIDATES, json={'queries': ['Warren']}, headers={'X-API-Key': read.secret}).status_code == 401


def test_candidate_response_tenant_scope_primary_domain_and_final_validation(client):
    c, _ = client
    response = c.post(CANDIDATES, json={'queries': ['Warren Buffett', 'Private to Beta']}, headers={**OWNER, 'Host': 'preview.alpha.test', 'X-Forwarded-Host': 'evil.example'})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['count'] == 1 and data['unmatched_queries'] == ['Private to Beta']
    target = data['results'][0]
    assert target['url'] == 'https://alpha.test/biography/warren-buffett'
    result = c.post(VALIDATE, json={'targets': [{'kind': target['kind'], 'slug': target['slug'], 'url': target['url']}],
                                  'source': {'kind': 'article', 'slug': 'a-new-draft'}}, headers=OWNER)
    assert result.status_code == 200 and result.json()['all_valid']
    assert result.json()['results'][0]['url_changed'] is False


@pytest.mark.parametrize('payload', [
    {}, {'queries': []}, {'queries': [' ']}, {'queries': ['x'] * 11}, {'queries': ['x' * 257]},
    {'queries': [123]}, {'queries': ['x'], 'limit': True}, {'queries': ['x'], 'limit': 0},
    {'queries': ['x'], 'limit': 51}, {'queries': ['x'], 'types': []}, {'queries': ['x'], 'types': ['unknown']},
    {'queries': ['x'], 'source': {'kind': 'article', 'slug': '../private'}}, {'queries': ['x'], 'extra': 'bad'},
])
def test_rejects_invalid_candidate_requests(client, payload):
    c, _ = client
    response = c.post(CANDIDATES, json=payload, headers=OWNER)
    assert response.status_code == 422
    assert response.headers['cache-control'] == 'no-store'


@pytest.mark.parametrize('payload', [{}, {'targets': [{}]}, {'targets': [{'kind': 'article', 'slug': 'x'}] * 101},
    {'targets': [{'kind': 'article', 'slug': 'x', 'url': 'x' * 4097}]}])
def test_rejects_invalid_validation_requests(client, payload):
    c, _ = client
    assert c.post(VALIDATE, json=payload, headers=OWNER).status_code == 422


def test_agent_instructions_and_openapi_describe_link_discovery(client):
    c, _ = client
    instructions = c.get('/api/agent/instructions', headers=OWNER)
    assert CANDIDATES in instructions.text and VALIDATE in instructions.text
    assert {r['scope'] for r in instructions.json()['routes'] if r['path'] in {CANDIDATES, VALIDATE}} == {'content:read'}
    schema = c.get('/openapi.json').json()
    assert 'post' in schema['paths'][CANDIDATES] and 'post' in schema['paths'][VALIDATE]


def test_read_only_post_uses_public_view_only_after_authentication(client, monkeypatch):
    c, app = client
    calls = []
    def public_view(self):
        calls.append(True)
        return self
    monkeypatch.setattr(MockDatabase, 'for_public_request', public_view, raising=False)
    assert c.post(CANDIDATES, json={'queries': ['Warren']}).status_code == 401
    assert not calls
    assert c.post(CANDIDATES, json={'queries': ['Warren']}, headers=OWNER).status_code == 200
    assert len(calls) == 1
    assert c.post(VALIDATE, json={'targets': [{'kind': 'biography', 'slug': 'warren-buffett'}]}, headers=OWNER).status_code == 200
    assert len(calls) == 1


def test_canonical_origin_prefers_public_domain_over_local_first_entry(client, monkeypatch):
    from pythoncontent.tenancy import TenantRegistry
    c, app = client
    monkeypatch.setattr(app.state, 'tenants', TenantRegistry.from_json(
        '[{"id":"alpha","name":"Alpha","domains":["localhost","alpha.test"]}]'))
    response = c.post(CANDIDATES, json={'queries': ['Warren']}, headers={**OWNER, 'Host': 'localhost:8001'})
    assert response.json()['results'][0]['url'] == 'https://alpha.test/biography/warren-buffett'
    monkeypatch.setattr(app.state, 'tenants', TenantRegistry.from_json(
        '[{"id":"alpha","name":"Alpha","domains":["localhost"]}]'))
    response = c.post(CANDIDATES, json={'queries': ['Warren']}, headers={**OWNER, 'Host': 'localhost:8001', 'X-Forwarded-Host': 'evil.example'})
    assert response.json()['results'][0]['url'] == 'https://localhost:8001/biography/warren-buffett'
