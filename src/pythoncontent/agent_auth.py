"""Owner authentication and least-privilege agent authentication for content APIs."""

from dataclasses import dataclass
import hmac
import os
from typing import Annotated

from fastapi import Header, HTTPException, Request

from pythoncontent.agent_keys import ContentScope, agent_secret_id


@dataclass(frozen=True)
class OwnerPrincipal:
    tenant_id: str
    scopes: tuple[ContentScope, ...] = tuple(ContentScope)
    owner: bool = True


def supplied_key(request: Request, supplied: str | None = None) -> str | None:
    api_keys = request.headers.getlist('x-api-key')
    authorizations = request.headers.getlist('authorization')
    if len(api_keys) > 1 or len(authorizations) > 1:
        raise HTTPException(401, 'Provide one API key')
    header_key = api_keys[0] if api_keys else supplied
    bearer = None
    if authorizations:
        scheme, separator, bearer = authorizations[0].partition(' ')
        if scheme.lower() != 'bearer' or not separator or not bearer or ' ' in bearer:
            raise HTTPException(401, 'Invalid authorization header')
    if header_key is not None and bearer is not None and not hmac.compare_digest(header_key.encode(), bearer.encode()):
        raise HTTPException(401, 'Conflicting API keys')
    return bearer if bearer is not None else header_key


def _owner_key(request):
    bound = getattr(request.app.state, 'owner_keys', None)
    if bound is not None:
        return bound.get(request.state.tenant.api_key_env, '')
    return os.environ.get(request.state.tenant.api_key_env, '').strip()


def request_key_store(request):
    store = getattr(request.state, 'agent_keys', None)
    if store is None and getattr(request.app.state, 'site_runtimes', None) is None:
        store = getattr(request.app.state, 'agent_keys', None)
    if store is None:
        raise HTTPException(503, 'Agent credentials are unavailable for this site')
    return store


def require_owner_key(request: Request) -> OwnerPrincipal:
    supplied = supplied_key(request)
    expected = _owner_key(request)
    if not expected:
        raise HTTPException(503, 'Content editing is disabled: API key is not configured')
    if supplied is None or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(401, 'Invalid or missing owner API key')
    principal = OwnerPrincipal(request.state.tenant.id)
    request.state.agent_principal = principal
    return principal


def _authenticate_content(request: Request, supplied=None):
    supplied = supplied_key(request, supplied)
    expected = _owner_key(request)
    if expected and supplied is not None and hmac.compare_digest(supplied.encode(), expected.encode()):
        principal = OwnerPrincipal(request.state.tenant.id)
    elif agent_secret_id(supplied) is not None:
        store = request_key_store(request)
        principal = store.authenticate(request.state.tenant.id, supplied) if store is not None else None
        if principal is None:
            raise HTTPException(401, 'Invalid or missing API key')
    else:
        if not expected:
            raise HTTPException(503, 'Content editing is disabled: API key is not configured')
        raise HTTPException(401, 'Invalid or missing API key')
    request.state.agent_principal = principal
    return principal


def require_content_read_key(request: Request, supplied: Annotated[str | None, Header(alias="X-API-Key")] = None):
    """Authorize read-only operations independently of their HTTP method."""
    principal = _authenticate_content(request, supplied)
    if ContentScope.READ not in principal.scopes:
        raise HTTPException(403, 'API key does not grant the required content scope')
    return principal


def require_content_key(request: Request, supplied: Annotated[str | None, Header(alias="X-API-Key")] = None):
    principal = _authenticate_content(request, supplied)
    scope = {'GET':ContentScope.READ, 'HEAD':ContentScope.READ, 'POST':ContentScope.CREATE,
             'PUT':ContentScope.UPDATE, 'PATCH':ContentScope.UPDATE, 'DELETE':ContentScope.DELETE}.get(request.method)
    route_path = getattr(request.scope.get('route'), 'path', request.url.path)
    # Appending nested entries/uploads edits an existing biography document.
    if request.method == 'POST' and route_path.startswith('/api/biographies/'):
        scope = ContentScope.UPDATE
    if scope is None or scope not in principal.scopes:
        raise HTTPException(403, 'API key does not grant the required content scope')
    request.state.agent_principal = principal
    return principal
