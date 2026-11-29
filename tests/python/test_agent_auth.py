"""Agent credentials are tested with local memory and recording SQL sessions only."""

from datetime import datetime, timedelta, timezone
import hashlib
import re
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable


def keys_module():
    from pythoncontent import agent_keys
    return agent_keys


def test_issue_lists_metadata_and_stores_only_a_digest():
    keys = keys_module()
    store = keys.InMemoryAgentKeyStore()
    issued = store.issue('alpha', 'Writing agent', ['content:read', 'content:create'])
    assert re.fullmatch(r'pc_agent_[0-9a-f-]{36}\.[A-Za-z0-9_-]{43}', issued.secret)
    assert store.authenticate('alpha', issued.secret).id == issued.id
    assert store.authenticate('beta', issued.secret) is None
    assert store.authenticate('alpha', issued.secret + 'x') is None
    listing = store.list('alpha')
    assert len(listing) == 1 and listing[0].id == issued.id
    assert 'secret' not in listing[0].model_dump()
    assert issued.secret not in repr(issued)
    assert issued.secret not in repr(store)
    assert issued.secret not in repr(vars(store))
    assert hashlib.sha256(issued.secret.encode()).hexdigest() in repr(vars(store))
    assert store.list('beta') == []


def test_rotate_invalidates_previous_secret_and_revoke_is_tenant_scoped():
    store = keys_module().InMemoryAgentKeyStore()
    first = store.issue('alpha', 'Agent', ['content:read'])
    assert store.revoke('beta', first.id) is False
    assert store.rotate('beta', first.id) is None
    rotated = store.rotate('alpha', first.id)
    assert rotated.id == first.id and rotated.secret != first.secret
    assert store.authenticate('alpha', first.secret) is None
    assert store.authenticate('alpha', rotated.secret).id == first.id
    assert store.revoke('alpha', first.id) is True
    assert store.authenticate('alpha', rotated.secret) is None
    assert store.rotate('alpha', first.id) is None
    assert store.list('alpha')[0].revoked_at is not None


def test_expired_key_never_authenticates():
    store = keys_module().InMemoryAgentKeyStore()
    issued = store.issue('alpha', 'Expired', ['content:read'], datetime.now(timezone.utc) - timedelta(seconds=1))
    assert store.authenticate('alpha', issued.secret) is None


@pytest.mark.parametrize('tenant,name,scopes,expiry', [
    ('Alpha', 'Agent', ['content:read'], None),
    ('alpha\n', 'Agent', ['content:read'], None),
    ('alpha', '', ['content:read'], None),
    ('alpha', '  ', ['content:read'], None),
    ('alpha', 'Agent', [], None),
    ('alpha', 'Agent', ['admin'], None),
    ('alpha', 'Agent', 'content:read', None),
    ('alpha', 'Agent', ['content:read'], datetime(2030, 1, 1)),
])
def test_store_validates_public_issue_arguments(tenant, name, scopes, expiry):
    with pytest.raises((ValueError, ValidationError)):
        keys_module().InMemoryAgentKeyStore().issue(tenant, name, scopes, expiry)


@pytest.fixture
def agent_client(monkeypatch):
    from pythoncontent.agent_api import router, public_router
    from pythoncontent.agent_auth import require_content_key
    from pythoncontent.database import MockDatabase
    from pythoncontent.tenancy import TenantMiddleware, TenantRegistry
    app = FastAPI()
    app.state.agent_keys = keys_module().InMemoryAgentKeyStore()
    app.state.database = MockDatabase()
    app.state.tenants = TenantRegistry.from_json('[{"id":"alpha","name":"Alpha","domains":["alpha.test"]},{"id":"beta","name":"Beta","domains":["beta.test"]}]')
    app.add_middleware(TenantMiddleware)
    app.include_router(router)
    app.include_router(public_router)

    @app.api_route('/protected', methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'], dependencies=[Depends(require_content_key)])
    def protected(request: Request):
        return {'tenant_id': request.state.agent_principal.tenant_id}

    monkeypatch.setenv('PYTHONCONTENT_API_KEY_ALPHA', 'alpha-owner')
    monkeypatch.setenv('PYTHONCONTENT_API_KEY_BETA', 'beta-owner')
    with TestClient(app, base_url='http://alpha.test') as client:
        yield client, app.state.agent_keys


def test_owner_can_manage_keys_using_either_header_without_leaking_secrets(agent_client):
    client, store = agent_client
    issued = client.post('/api/agent-keys', json={'name': 'Editor', 'scopes': ['content:read', 'content:update']}, headers={'Authorization': 'Bearer alpha-owner'})
    assert issued.status_code == 201
    data = issued.json()
    assert data['tenant_id'] == 'alpha' and data['secret'].startswith('pc_agent_')
    listing = client.get('/api/agent-keys', headers={'X-API-Key': 'alpha-owner'})
    assert listing.status_code == 200 and len(listing.json()) == 1
    assert data['secret'] not in listing.text and 'secret' not in listing.json()[0]
    rotated = client.post(f"/api/agent-keys/{data['id']}/rotate", headers={'X-API-Key': 'alpha-owner'})
    assert rotated.status_code == 200 and rotated.json()['secret'] != data['secret']
    assert store.authenticate('alpha', data['secret']) is None
    assert client.delete(f"/api/agent-keys/{data['id']}", headers={'X-API-Key': 'alpha-owner'}).status_code == 204
    assert store.authenticate('alpha', rotated.json()['secret']) is None


def test_agents_cannot_manage_keys_and_other_tenant_keys_are_not_found(agent_client):
    client, store = agent_client
    agent = store.issue('alpha', 'Agent', ['content:read', 'content:create'])
    for headers in ({}, {'X-API-Key': 'wrong'}, {'X-API-Key': agent.secret}):
        assert client.get('/api/agent-keys', headers=headers).status_code == 401
        assert client.post('/api/agent-keys', json={'name': 'Other', 'scopes': ['content:read']}, headers=headers).status_code == 401
    other = store.issue('beta', 'Other', ['content:read'])
    assert client.delete(f'/api/agent-keys/{other.id}', headers={'X-API-Key': 'alpha-owner'}).status_code == 404
    assert client.post(f'/api/agent-keys/{other.id}/rotate', headers={'X-API-Key': 'alpha-owner'}).status_code == 404


def test_content_auth_enforces_method_scopes_and_tenant(agent_client):
    client, store = agent_client
    read = store.issue('alpha', 'Reader', ['content:read'])
    headers = {'Authorization': f'Bearer {read.secret}'}
    assert client.get('/protected', headers=headers).status_code == 200
    for method in ('post', 'put', 'patch', 'delete'):
        assert getattr(client, method)('/protected', headers=headers).status_code == 403
    assert client.get('/protected', headers={**headers, 'Host': 'beta.test'}).status_code == 401
    for method, scope in [('post','create'), ('put','update'), ('patch','update'), ('delete','delete')]:
        key = store.issue('alpha', scope, [f'content:{scope}'])
        assert getattr(client, method)('/protected', headers={'X-API-Key': key.secret}).status_code == 200
    assert client.delete('/protected', headers={'X-API-Key': 'alpha-owner'}).status_code == 200
    store.revoke('alpha', read.id)
    assert client.get('/protected', headers=headers).status_code == 401


def test_agent_keys_work_without_owner_configuration_and_bad_legacy_keys_skip_store(agent_client, monkeypatch):
    client, store = agent_client
    issued = store.issue('alpha', 'Reader', ['content:read'])
    monkeypatch.delenv('PYTHONCONTENT_API_KEY_ALPHA')
    assert client.get('/protected', headers={'X-API-Key': issued.secret}).status_code == 200
    assert client.get('/protected').status_code == 503
    monkeypatch.setattr(store, 'authenticate', lambda *_: pytest.fail('Malformed keys must not query storage'))
    assert client.get('/protected', headers={'X-API-Key': 'wrong'}).status_code == 503
    assert client.get('/protected', headers={'X-API-Key': 'pc_agent_bad'}).status_code == 503


def test_auth_rejects_conflicting_or_duplicate_headers(agent_client):
    client, _ = agent_client
    assert client.get('/protected', headers={'X-API-Key':'alpha-owner','Authorization':'Bearer beta-owner'}).status_code == 401
    assert client.get('/protected', headers=[('X-API-Key','alpha-owner'),('X-API-Key','alpha-owner')]).status_code == 401
    assert client.get('/protected', headers={'X-API-Key':'alpha-owner','Authorization':'Bearer alpha-owner'}).status_code == 200


def test_discovery_is_public_and_instructions_and_schema_require_read(agent_client):
    client, store = agent_client
    assert client.get('/agents.txt').status_code == 200
    assert '/api/agent/instructions' in client.get('/agents.txt').text
    assert client.get('/api/agent/instructions').status_code == 401
    writer = store.issue('alpha', 'Writer', ['content:create'])
    assert client.get('/api/agent/instructions', headers={'X-API-Key':writer.secret}).status_code == 403
    reader = store.issue('alpha', 'Reader', ['content:read'])
    response = client.get('/api/agent/instructions', headers={'X-API-Key':reader.secret})
    assert response.status_code == 200
    data = response.json()
    assert data['tenant_id'] == 'alpha'
    assert data['schema_url'] == '/api/agent/schema'
    assert 'If-Match' in response.text and '/api/content' in response.text
    assert reader.secret not in response.text and 'alpha-owner' not in response.text
    schema = client.get('/api/agent/schema', headers={'X-API-Key':reader.secret})
    assert schema.status_code == 200
    assert set(schema.json()['discriminator']['mapping']) == {'biography','article','product'}


@pytest.fixture
def persistent_keys():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    keys = keys_module()
    engine = create_engine('sqlite+pysqlite:///:memory:')
    keys.AgentApiKey.__table__.create(engine)
    yield keys.PostgresAgentKeyStore(sessionmaker(engine)), engine
    engine.dispose()


def test_persistent_keys_share_lifecycle_without_persisting_plaintext(persistent_keys):
    from sqlalchemy import text
    store, engine = persistent_keys
    issued = store.issue('alpha', 'Persistent', ['content:read'])
    assert store.authenticate('alpha', issued.secret).id == issued.id
    assert store.authenticate('beta', issued.secret) is None
    assert store.authenticate('alpha', issued.secret[:-1]+'!') is None
    assert store.list('beta') == [] and store.list('alpha')[0].name == 'Persistent'
    assert store.revoke('beta', issued.id) is False
    assert store.rotate('beta', issued.id) is None
    with engine.connect() as connection:
        persisted = connection.execute(text('SELECT * FROM agent_api_keys')).first()
        assert issued.secret not in repr(persisted)
        assert hashlib.sha256(issued.secret.encode()).hexdigest() in repr(persisted)
    rotated = store.rotate('alpha', issued.id)
    assert rotated.secret != issued.secret
    assert store.authenticate('alpha', issued.secret) is None
    assert store.authenticate('alpha', rotated.secret).id == issued.id
    assert store.revoke('alpha', issued.id)
    assert store.authenticate('alpha', rotated.secret) is None
    assert store.rotate('alpha', issued.id) is None
    assert store.list('alpha')[0].revoked_at is not None


def test_persistent_expiry_and_invalid_input_do_not_reach_session(persistent_keys):
    store, _ = persistent_keys
    issued = store.issue('alpha', 'Expired', ['content:read'], datetime.now(timezone.utc)-timedelta(seconds=1))
    assert store.authenticate('alpha', issued.secret) is None
    keys = keys_module()
    def forbidden():
        pytest.fail('Invalid input must not open sessions')
    store = keys.PostgresAgentKeyStore(forbidden)
    assert store.authenticate('alpha', 'bad-legacy-secret') is None
    assert store.revoke('alpha', 'bad-id') is False
    assert store.rotate('alpha', 'bad-id') is None
    with pytest.raises(ValueError):
        store.issue('alpha\n', 'Agent', ['content:read'])
    with pytest.raises(ValueError):
        store.issue('alpha', 'Agent', ['admin'])


def test_persistent_model_is_hash_only_and_factory_reuses_repository_sessions():
    from pythoncontent.database import MockDatabase, PostgresDatabase
    keys = keys_module()
    table = str(CreateTable(keys.AgentApiKey.__table__).compile(dialect=postgresql.dialect()))
    assert 'secret_hash VARCHAR(64) NOT NULL' in table
    assert 'tenant_id VARCHAR(63) NOT NULL' in table
    assert 'TIMESTAMP WITH TIME ZONE' in table
    assert 'ck_agent_api_keys_tenant_id' in table
    assert 'secret' not in set(keys.AgentApiKey.__table__.c.keys())
    assert isinstance(keys.build_agent_key_store(MockDatabase()), keys.InMemoryAgentKeyStore)
    factory = lambda: None
    store = keys.build_agent_key_store(PostgresDatabase(factory))
    assert isinstance(store, keys.PostgresAgentKeyStore) and store.session_factory is factory


def test_credentials_are_never_accepted_from_query_parameters(agent_client):
    client, _ = agent_client
    assert client.get('/protected?supplied=alpha-owner').status_code == 401
    assert client.get('/api/agent/instructions?supplied=alpha-owner').status_code == 401
    assert client.get('/api/agent-keys?supplied=alpha-owner').status_code == 401


def test_key_management_validates_expiry_scopes_names_and_tenant_input(agent_client):
    client, _ = agent_client
    for body in [
        {'name': 'Agent', 'scopes': ['admin']},
        {'name': 'Agent', 'scopes': []},
        {'name': 'Agent', 'scopes': ['content:read'], 'tenant_id':'beta'},
        {'name': 'Agent', 'scopes': ['content:read'], 'expires_at':'2030-01-01T00:00:00'},
        {'name': '\n', 'scopes': ['content:read']},
    ]:
        assert client.post('/api/agent-keys', json=body, headers={'X-API-Key':'alpha-owner'}).status_code == 422
    issued = client.post('/api/agent-keys', json={'name':'Agent','scopes':['content:read'],'expires_at':'2030-01-01T00:00:00Z'}, headers={'X-API-Key':'alpha-owner'})
    assert issued.status_code == 201 and issued.headers['cache-control'] == 'no-store'


def test_persistent_queries_always_filter_the_tenant_and_rotation_locks():
    keys = keys_module()
    statements = []
    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def begin(self): return self
        def scalar(self, statement): statements.append(statement); return None
        def scalars(self, statement): statements.append(statement); return []
    store = keys.PostgresAgentKeyStore(Session)
    store.list('alpha')
    store.revoke('alpha', uuid4())
    store.rotate('alpha', uuid4())
    secret = keys.InMemoryAgentKeyStore().issue('alpha', 'Agent', ['content:read']).secret
    store.authenticate('alpha', secret)
    assert len(statements) == 4
    for index, statement in enumerate(statements):
        compiled = statement.compile(dialect=postgresql.dialect())
        assert 'agent_api_keys.tenant_id =' in str(compiled).split('WHERE')[1]
        assert 'alpha' in compiled.params.values()
        if index in (1, 2):
            assert 'FOR UPDATE' in str(compiled)


def test_instructions_include_valid_example_document_and_bibliography(agent_client):
    from pythoncontent.content_schema import validated_document
    client, _ = agent_client
    response = client.get('/api/agent/instructions', headers={'X-API-Key':'alpha-owner'})
    data = response.json()
    example = validated_document(data['example_document'])
    assert example['kind'] == 'article'
    assert example['sources'][0]['url'].startswith('https://')
    assert any('docs/pythoncontent' in reference for reference in data['references'])


@pytest.mark.parametrize('collection', ['facts', 'sections', 'sources', 'related', 'tags', 'videos', 'timeline', 'images', 'images/upload'])
@pytest.mark.parametrize('scope,expected', [('content:update', 200), ('content:create', 403)])
def test_nested_biography_posts_require_update_scope(agent_client, collection, scope, expected):
    from pythoncontent.agent_auth import require_content_key
    client, store = agent_client
    path = f'/api/biographies/example-biography/{collection}'
    client.app.add_api_route(path, lambda: {'saved': True}, methods=['POST'], dependencies=[Depends(require_content_key)])
    issued = store.issue('alpha', 'Agent', [scope])
    assert client.post(path, headers={'X-API-Key':issued.secret}).status_code == expected


@pytest.mark.parametrize('path', ['/api/content', '/api/biographies'])
def test_root_content_posts_still_require_create_scope(agent_client, path):
    from pythoncontent.agent_auth import require_content_key
    client, store = agent_client
    client.app.add_api_route(path, lambda: {'created': True}, methods=['POST'], dependencies=[Depends(require_content_key)])
    creator = store.issue('alpha', 'Creator', ['content:create'])
    updater = store.issue('alpha', 'Updater', ['content:update'])
    assert client.post(path, headers={'X-API-Key':creator.secret}).status_code == 200
    assert client.post(path, headers={'X-API-Key':updater.secret}).status_code == 403


def test_agent_store_factory_supports_original_relational_repository():
    from pythoncontent import agent_keys as keys
    from pythoncontent.legacy_database import LegacyPostgresDatabase
    factory = lambda: None
    store = keys.build_agent_key_store(LegacyPostgresDatabase(factory))
    assert isinstance(store, keys.PostgresAgentKeyStore)
    assert store.session_factory is factory


def test_agent_store_factory_supports_existing_content_items_repository():
    from pythoncontent import agent_keys as keys
    from pythoncontent.content_items_database import ContentItemsDatabase
    factory = lambda: None
    store = keys.build_agent_key_store(ContentItemsDatabase(factory))
    assert isinstance(store, keys.PostgresAgentKeyStore)
    assert store.session_factory is factory
