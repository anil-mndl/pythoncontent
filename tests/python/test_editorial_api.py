from fastapi.testclient import TestClient
import pytest

from pythoncontent.agent_keys import InMemoryAgentKeyStore
from pythoncontent.database import MockDatabase
from pythoncontent.main import create_app
from test_editorial_queue import queue, record

CANDIDATES = '/api/content/refresh-candidates'
OWNER = {'Authorization': 'Bearer alpha-owner'}


@pytest.fixture
def client():
    app = create_app(environ={'DATABASE_BACKEND': 'mock', 'API_KEY_ALPHA': 'alpha-owner', 'API_KEY_BETA': 'beta-owner',
        'TENANTS': '[{"id":"alpha","name":"Alpha","domains":["alpha.test","preview.alpha.test"]},{"id":"beta","name":"Beta","domains":["beta.test"]}]'})
    app.state.database = MockDatabase()
    app.state.agent_keys = InMemoryAgentKeyStore()
    with TestClient(app, base_url='https://alpha.test') as c:
        yield c, app


@pytest.fixture
def projected_queue(monkeypatch):
    calls = []
    def repository_queue(self):
        calls.append(self.tenant_id)
        rows = [record('alpha-story', body='private body')] if self.tenant_id == 'alpha' else [record('beta-secret')]
        return queue(rows, popularity_available=True)
    monkeypatch.setattr(MockDatabase, 'editorial_queue', repository_queue, raising=False)
    return calls


def test_endpoint_requires_read_scope_and_checks_tenant_and_revocation(client, projected_queue):
    c, app = client
    reader = app.state.agent_keys.issue('alpha', 'Reader', ['content:read'])
    writer = app.state.agent_keys.issue('alpha', 'Writer', ['content:create', 'content:update'])
    for headers, status in [({}, 401), ({'X-API-Key': writer.secret}, 403),
                            ({'Host': 'beta.test', 'X-API-Key': reader.secret}, 401)]:
        response = c.get(CANDIDATES, headers=headers)
        assert response.status_code == status
        assert response.headers['cache-control'] == 'no-store'
    assert projected_queue == []
    response = c.get(CANDIDATES, headers={'X-API-Key': reader.secret})
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'no-store'
    assert response.json()['results'][0]['slug'] == 'alpha-story'
    assert projected_queue == ['alpha']
    app.state.agent_keys.revoke('alpha', reader.id)
    assert c.get(CANDIDATES, headers={'X-API-Key': reader.secret}).status_code == 401
    assert projected_queue == ['alpha']


def test_primary_domain_ignores_forwarded_host_and_response_omits_body(client, projected_queue):
    c, _ = client
    response = c.get(CANDIDATES, headers={**OWNER, 'Host': 'preview.alpha.test', 'X-Forwarded-Host': 'evil.example'})
    assert response.status_code == 200, response.text
    assert response.json()['results'][0]['url'] == 'https://alpha.test/article/alpha-story'
    assert 'private body' not in response.text and 'beta-secret' not in response.text


@pytest.mark.parametrize('params', [
    {'stale_days': 0}, {'stale_days': 36501}, {'stale_days': 'true'}, {'stale_days': '1.5'},
    {'limit': 0}, {'limit': 101}, {'limit': 'true'}, {'limit': '1.5'},
    {'kind': 'product'}, {'kind': 'unknown'}, {'slug': 'alpha-story'},
    {'kind': 'article', 'slug': '../private'}, {'kind': 'article', 'slug': 'Bad'},
    {'kind': 'article', 'slug': 'x' * 201}, {'fresh': 'not-a-boolean'},
])
def test_invalid_queries_are_422_and_no_store(client, projected_queue, params):
    c, _ = client
    response = c.get(CANDIDATES, params=params, headers=OWNER)
    assert response.status_code == 422, response.text
    assert response.headers['cache-control'] == 'no-store'
    assert projected_queue == []


def test_query_options_are_applied_to_queue(client, projected_queue):
    c, _ = client
    response = c.get(CANDIDATES, params={'kind': 'article', 'slug': 'alpha-story', 'stale_days': 36500, 'limit': 1}, headers=OWNER)
    assert response.status_code == 200, response.text
    assert response.json()['count'] == 0
    response = c.get(CANDIDATES, params={'kind': 'biography', 'slug': 'alpha-story', 'stale_days': 1, 'limit': 100}, headers=OWNER)
    assert response.status_code == 200 and response.json()['count'] == 0
    response = c.get(CANDIDATES, params={'kind': 'article', 'slug': 'alpha-story', 'stale_days': 1}, headers=OWNER)
    assert response.status_code == 200 and response.json()['count'] == 1


def test_all_editorial_views_are_fresh_and_selected_only_after_authentication(client, monkeypatch):
    c, _ = client
    calls = []
    public_repository = MockDatabase(tenant_id='public')
    fresh_repository = MockDatabase(tenant_id='fresh')
    def public_view(self):
        calls.append('public')
        return public_repository
    def fresh_view(self):
        calls.append('fresh')
        return fresh_repository
    def repository_queue(self):
        calls.append('queue')
        return queue([record(self.tenant_id)], popularity_available=True)
    monkeypatch.setattr(MockDatabase, 'for_public_request', public_view, raising=False)
    monkeypatch.setattr(MockDatabase, 'for_request', fresh_view, raising=False)
    monkeypatch.setattr(MockDatabase, 'editorial_queue', repository_queue, raising=False)
    for params in [{}, {'fresh': True}]:
        assert c.get(CANDIDATES, params=params).status_code == 401
        assert calls == []
    response = c.get(CANDIDATES, headers=OWNER)
    assert response.status_code == 200, response.text
    assert calls == ['fresh', 'queue']
    assert response.json()['results'][0]['slug'] == 'fresh'
    calls.clear()
    response = c.get(CANDIDATES, params={'fresh': 'true'}, headers=OWNER)
    assert response.status_code == 200, response.text
    assert calls == ['fresh', 'queue']
    assert response.json()['results'][0]['slug'] == 'fresh'
    calls.clear()
    assert c.get(CANDIDATES, params={'fresh': 'false'}, headers=OWNER).status_code == 200
    assert calls == ['fresh', 'queue']


def test_unsupported_repository_returns_empty_queue_without_loading_documents(client, monkeypatch):
    c, _ = client
    def forbidden_read(self, *args, **kwargs):
        pytest.fail('Refresh queue must never load the document corpus')
    monkeypatch.setattr(MockDatabase, 'list_content', forbidden_read)
    # A native repository may be added independently; this test owns only the unsupported boundary.
    monkeypatch.delattr(MockDatabase, 'editorial_queue', raising=False)
    response = c.get(CANDIDATES, headers=OWNER)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['count'] == result['eligible_total'] == result['unknown_date_count'] == 0
    assert result['popularity_available'] is False and result['popularity_basis'] is None
    assert result['results'] == []


def test_openapi_declares_query_types_bounds_and_response(client):
    c, _ = client
    schema = c.get('/openapi.json').json()
    instructions = c.get('/api/agent/instructions', headers=OWNER).json()
    route = next(route for route in instructions['routes'] if route['path'] == CANDIDATES)
    assert route['method'] == 'GET' and route['scope'] == 'content:read'
    operation = schema['paths'][CANDIDATES]['get']
    parameters = {item['name']: item['schema'] for item in operation['parameters'] if item['in'] == 'query'}
    assert parameters['fresh']['type'] == 'boolean' and parameters['fresh']['default'] is False
    for name, default, minimum, maximum in [('stale_days', 180, 1, 36500), ('limit', 20, 1, 100)]:
        assert {key: parameters[name][key] for key in ('type', 'default', 'minimum', 'maximum')} == {
            'type': 'integer', 'default': default, 'minimum': minimum, 'maximum': maximum}
    assert parameters['kind']['anyOf'][0]['enum'] == ['biography', 'article']
    assert parameters['slug']['anyOf'][0]['maxLength'] == 200
    assert operation['responses']['200']['content']['application/json']['schema']['$ref'].endswith('/RefreshCandidateResponse')


def test_database_unavailable_response_is_no_store_and_does_not_leak_metadata(client, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError
    c, _ = client
    def unavailable_queue(self):
        raise SQLAlchemyError('private database details')
    monkeypatch.setattr(MockDatabase, 'editorial_queue', unavailable_queue, raising=False)
    response = c.get(CANDIDATES, headers=OWNER)
    assert response.status_code == 503
    assert response.headers.get('cache-control') == 'no-store'
    assert response.json() == {'detail': 'Site database is unavailable'}
    assert 'private database details' not in response.text
