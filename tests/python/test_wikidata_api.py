from copy import deepcopy
import importlib

from fastapi.testclient import TestClient
import pytest

from pythoncontent.agent_keys import InMemoryAgentKeyStore
from pythoncontent.database import MockDatabase
from pythoncontent.main import create_app

ENDPOINT = '/api/wikidata/Q42'
OWNER = {'Authorization': 'Bearer alpha-owner'}


@pytest.fixture
def client():
    app = create_app(environ={'DATABASE_BACKEND': 'mock', 'API_KEY_ALPHA': 'alpha-owner',
        'API_KEY_BETA': 'beta-owner',
        'TENANTS': '[{"id":"alpha","name":"Alpha","domains":["alpha.test"]},{"id":"beta","name":"Beta","domains":["beta.test"]}]'})
    app.state.database = MockDatabase()
    app.state.agent_keys = InMemoryAgentKeyStore()
    with TestClient(app, base_url='https://alpha.test') as c:
        yield c, app


def test_wikidata_endpoint_exists_and_requires_authentication(client):
    c, _ = client
    response = c.get(ENDPOINT)
    assert response.status_code == 401
    assert response.headers['cache-control'] == 'no-store'


@pytest.fixture
def service(client):
    _, app = client
    module = importlib.import_module('pythoncontent.wikidata_api')
    class FakeService:
        def __init__(self):
            self.calls = []
            self.error = None
        def lookup(self, qid):
            self.calls.append(qid)
            if self.error:
                raise self.error
            return {'qid': qid, 'requested_qid': qid, 'name': 'Example Person',
                    'description': 'Fixture subject', 'source_url': 'https://www.wikidata.org/wiki/' + qid,
                    'fetched_at': '2026-12-04T12:00:00Z', 'complete': True, 'warnings': [],
                    'values': {'occupations': ['actor', 'television actor'], 'children': 0},
                    'facts': [{'key': 'occupations', 'label': 'Occupations', 'values': ['actor', 'television actor']},
                              {'key': 'children', 'label': 'Number of children', 'value': '0'}],
                    'statements': {}}
    instance = FakeService()
    app.dependency_overrides[module.get_wikidata_service] = lambda: instance
    return instance


def test_only_read_authorized_owner_or_agent_can_fetch_and_keys_are_site_scoped(client, service):
    c, app = client
    reader = app.state.agent_keys.issue('alpha', 'Reader', ['content:read'])
    writer = app.state.agent_keys.issue('alpha', 'Writer', ['content:create', 'content:update'])
    for headers, status in [({}, 401), ({'X-API-Key': writer.secret}, 403),
            ({'Host': 'beta.test', 'X-API-Key': reader.secret}, 401)]:
        response = c.get(ENDPOINT, headers=headers)
        assert response.status_code == status
        assert response.headers['cache-control'] == 'no-store'
    assert service.calls == []
    for headers in (OWNER, {'X-API-Key': reader.secret}):
        response = c.get(ENDPOINT, headers=headers)
        assert response.status_code == 200, response.text
        assert response.headers['cache-control'] == 'no-store'
        data = response.json()
        assert data['values']['occupations'] == ['actor', 'television actor']
        assert data['values']['children'] == 0
        assert data['facts'][0]['values'] == ['actor', 'television actor']
    app.state.agent_keys.revoke('alpha', reader.id)
    assert c.get(ENDPOINT, headers={'X-API-Key': reader.secret}).status_code == 401
    assert service.calls == ['Q42', 'Q42']


@pytest.mark.parametrize('qid', ['Q0', 'Q-1', 'Q', '42', 'Qabc', 'Q1x', 'Q' + '1' * 16])
def test_invalid_qid_rejected_before_upstream_fetch(client, service, qid):
    c, _ = client
    response = c.get('/api/wikidata/' + qid, headers=OWNER)
    assert response.status_code == 422
    assert response.headers['cache-control'] == 'no-store'
    assert not service.calls


def test_lowercase_qid_is_normalized_and_no_content_is_read_or_written(client, service, monkeypatch):
    c, app = client
    before = deepcopy(app.state.database.documents)
    def forbidden(*args, **kwargs):
        pytest.fail('Wikidata lookup must not read/write biography content')
    for name in ('list_content', 'get_content', 'replace_content', 'create_content', 'delete_content'):
        monkeypatch.setattr(MockDatabase, name, forbidden)
    response = c.get('/api/wikidata/q42', headers=OWNER)
    assert response.status_code == 200, response.text
    assert service.calls == ['Q42']
    assert response.json()['qid'] == 'Q42'
    assert app.state.database.documents == before


@pytest.mark.parametrize(('exception', 'status'), [
    ('WikidataNotFound', 404), ('WikidataTimeout', 504),
    ('WikidataUnavailable', 503), ('WikidataUpstreamError', 502),
])
def test_safe_upstream_error_responses(client, service, exception, status):
    module = importlib.import_module('pythoncontent.wikidata')
    c, _ = client
    service.error = getattr(module, exception)('private upstream response')
    response = c.get(ENDPOINT, headers=OWNER)
    assert response.status_code == status, response.text
    assert response.headers['cache-control'] == 'no-store'
    assert 'private upstream response' not in response.text


def test_openapi_and_agent_instructions_advertise_read_only_lookup(client):
    c, _ = client
    schema = c.get('/openapi.json').json()
    operation = schema['paths']['/api/wikidata/{qid}']['get']
    assert '200' in operation['responses']
    assert operation['responses']['200']['content']['application/json']['schema']['$ref'].endswith('/WikidataResponse')
    instructions = c.get('/api/agent/instructions', headers=OWNER).json()
    route = next(route for route in instructions['routes'] if route['path'] == '/api/wikidata/{qid}')
    assert route['method'] == 'GET' and route['scope'] == 'content:read'
    assert 'workflows/wikidata.md' in instructions['references']
