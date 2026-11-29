"""Reuse a relational projection within one request, never across requests."""
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from pythoncontent.tenancy import TenantMiddleware, TenantRegistry


def test_tenant_middleware_binds_a_fresh_database_view_per_request():
    generations = []

    class Repository:
        def for_request(self):
            view = SimpleNamespace(generation=len(generations) + 1)
            generations.append(view)
            return view

    registry = TenantRegistry.from_json('[{"id":"default","name":"Biog","domains":["testserver"]}]')
    app = FastAPI()
    runtime = SimpleNamespace(database=Repository(), agent_keys=object(), theme='editorial')
    app.state.site_runtimes = SimpleNamespace(get=lambda site_id: runtime)
    app.state.tenants = registry
    app.add_middleware(TenantMiddleware)

    @app.get('/check')
    def check(request: Request):
        return {'generation': request.state.database.generation,
                'same_view': request.state.database is generations[-1]}

    with TestClient(app) as client:
        first = client.get('/check')
        second = client.get('/check')
    assert first.json() == {'generation': 1, 'same_view': True}
    assert second.json() == {'generation': 2, 'same_view': True}
    assert generations[0] is not generations[1]
