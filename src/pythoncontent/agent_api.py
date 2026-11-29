"""Owner-only key management and machine-readable content authoring instructions."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict

from pythoncontent.agent_auth import require_content_key, require_owner_key, request_key_store
from pythoncontent.agent_keys import AgentKeyMetadata, AgentKeyRequest, IssuedAgentKey
from pythoncontent.content_schema import ContentDocument, content_document_adapter

router = APIRouter(tags=['Agent API'])
public_router = APIRouter(tags=['Agent discovery'])
Owner = Annotated[object, Depends(require_owner_key)]
Reader = Annotated[object, Depends(require_content_key)]


@router.get('/api/agent-keys', response_model=list[AgentKeyMetadata])
def list_keys(request: Request, owner: Owner):
    return request_key_store(request).list(request.state.tenant.id)


@router.post('/api/agent-keys', status_code=201, response_model=IssuedAgentKey)
def issue_key(request: Request, body: AgentKeyRequest, owner: Owner, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    return request_key_store(request).issue(request.state.tenant.id, body.name, body.scopes, body.expires_at)


@router.delete('/api/agent-keys/{key_id}', status_code=204)
def revoke_key(request: Request, key_id: UUID, owner: Owner):
    if not request_key_store(request).revoke(request.state.tenant.id, key_id):
        raise HTTPException(404, 'Agent key not found')
    return Response(status_code=204)


@router.post('/api/agent-keys/{key_id}/rotate', response_model=IssuedAgentKey)
def rotate_key(request: Request, key_id: UUID, owner: Owner, response: Response):
    issued = request_key_store(request).rotate(request.state.tenant.id, key_id)
    if issued is None:
        raise HTTPException(404, 'Active agent key not found')
    response.headers['Cache-Control'] = 'no-store'
    return issued


class AgentRoute(BaseModel):
    model_config = ConfigDict(extra='forbid')
    method: str
    path: str
    scope: str
    purpose: str


class AgentInstructions(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int = 1
    tenant_id: str
    tenant_name: str
    schema_url: str = '/api/agent/schema'
    openapi_url: str = '/openapi.json'
    authentication: str
    tenant_routing: str
    routes: list[AgentRoute]
    workflow: list[str]
    references: list[str]
    example_document: ContentDocument


@router.get('/api/agent/instructions', response_model=AgentInstructions)
def instructions(request: Request, reader: Reader, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    return AgentInstructions(
        tenant_id=request.state.tenant.id, tenant_name=request.state.tenant.name,
        authentication='Send Authorization: Bearer <agent-key> or X-API-Key: <agent-key>. Never include credentials in URLs or content. Owner keys manage credentials at /api/agent-keys; agent keys cannot manage keys.',
        tenant_routing='The configured request Host selects the tenant. Keys and all content operations are confined to that tenant; keep the same host for every request.',
        routes=[
            AgentRoute(method='GET', path='/api/content', scope='content:read', purpose='List content in this tenant.'),
            AgentRoute(method='GET', path='/api/content/{kind}/{slug}', scope='content:read', purpose='Read a document and its current ETag.'),
            AgentRoute(method='POST', path='/api/content', scope='content:create', purpose='Create a complete validated document.'),
            AgentRoute(method='PUT', path='/api/content/{kind}/{slug}', scope='content:update', purpose='Replace a complete document; send If-Match.'),
            AgentRoute(method='PATCH', path='/api/content/{kind}/{slug}', scope='content:update', purpose='Update document fields; send If-Match.'),
            AgentRoute(method='DELETE', path='/api/content/{kind}/{slug}', scope='content:delete', purpose='Delete a document; send If-Match.'),
        ],
        workflow=[
            'Fetch /api/agent/schema and validate against the biography, article, or product schema. Use schema_version 1 and an immutable kind and slug.',
            'For updates and deletes, GET the current document first and preserve the quoted ETag response header. Send it exactly in If-Match. A missing precondition returns 428; a stale ETag returns 412. Re-read and reconcile before retrying.',
            'Keep embedded sources and bibliography entries accurate and present for factual claims. Use the schema for required fields and allowed nested objects.',
            'Use the content routes above for all content types. Successful writes invalidate the tenant page cache. A duplicate kind/slug returns 409; validation errors return 422; absent content returns 404.',
            'Only create or update content when authorized by the owner. Never copy agent credentials into documents, citations, logs, or public pages.',
        ],
        references=['/docs', '/openapi.json', '/api/agent/schema',
                    'docs/pythoncontent/content-types.md', 'docs/pythoncontent/editing-api.md'],
        example_document={
            'schema_version':1, 'kind':'article', 'slug':'example-article',
            'title':'Example article', 'category':'Examples', 'summary':'A document structure example.',
            'cover':{'kind':'monogram', 'initials':'EX', 'tone':'sage'},
            'intro':'Replace this example with authorized, sourced content.',
            'sections':[{'id':'overview', 'title':'Overview', 'paragraphs':['Write the article here.']}],
            'sources':[{'name':'Replace with a verified primary source', 'url':'https://example.org/reference'}],
            'seo':{'title':'Example article', 'description':'An example article document.'},
            'reading_minutes':1,
        },
    )


@router.get('/api/agent/schema')
def schema(reader: Reader, response: Response) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    return content_document_adapter.json_schema()


@public_router.get('/agents.txt', response_class=PlainTextResponse)
def public_instructions():
    return ('Content agent API\n'
            'Canonical instructions: /api/agent/instructions\n'
            'Document JSON Schema: /api/agent/schema\n'
            'OpenAPI: /openapi.json\n'
            'Authenticate to instructions/schema with an owner-issued tenant-scoped agent key.\n'
            'Use Authorization: Bearer <agent-key> or X-API-Key: <agent-key>.\n'
            'The request Host selects the tenant. Never put credentials in URLs or content.\n')
