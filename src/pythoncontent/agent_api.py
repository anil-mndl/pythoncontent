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
            AgentRoute(method='GET', path='/api/wikidata/{qid}', scope='content:read', purpose='Read Avocado-style Wikidata key/value quick facts and biography-ready facts for a Q-ID; never modifies site content.'),
            AgentRoute(method='GET', path='/api/content', scope='content:read', purpose='List content in this tenant.'),
            AgentRoute(method='GET', path='/api/content/refresh-candidates', scope='content:read', purpose='Find historically popular biographies/articles older than a configurable cutoff; use exact kind/slug and fresh=true to recheck eligibility before editing.'),
            AgentRoute(method='POST', path='/api/content/link-candidates', scope='content:read', purpose='Discover ranked published link targets using up to ten query variations.'),
            AgentRoute(method='POST', path='/api/content/validate-links', scope='content:read', purpose='Recheck up to 100 target identities against current data before publishing.'),
            AgentRoute(method='GET', path='/api/content/{kind}/{slug}', scope='content:read', purpose='Read a document and its current ETag.'),
            AgentRoute(method='POST', path='/api/content', scope='content:create', purpose='Create a complete validated document.'),
            AgentRoute(method='PUT', path='/api/content/{kind}/{slug}', scope='content:update', purpose='Replace a complete document; send If-Match.'),
            AgentRoute(method='PATCH', path='/api/content/{kind}/{slug}', scope='content:update', purpose='Update document fields; send If-Match.'),
            AgentRoute(method='DELETE', path='/api/content/{kind}/{slug}', scope='content:delete', purpose='Delete a document; send If-Match.'),
        ],
        workflow=[
            'Fetch /api/agent/schema and validate against the biography, article, or product schema. Use schema_version 1 and an immutable kind and slug.',
            'For biography quick facts, follow workflows/wikidata.md and GET /api/wikidata/{qid}. Confirm the subject identity, review warnings, date precision, units, ranks, relationship qualifiers and references. Wikidata is an evidence lead, not automatic verification. Select and merge supported facts with existing facts, then PATCH the complete facts array using content:update and the current strong ETag. This lookup never updates a biography itself.',
            'For editorial maintenance, follow workflows/editorial-refresh.md. GET /api/content/refresh-candidates with stale_days (default 180), limit (default 20), and optional kind. Popularity is imported historical hits, not recent analytics; missing counters/dates are unknown. Stop on popularity_available=false and treat an empty queue as no work due.',
            'Before an editorial refresh write, repeat the queue request with the exact kind and slug, the same stale_days and fresh=true. An absent result means skip: the article may have been locked, hidden or recently updated. This fresh eligibility check is separate from the ETag-protected write and does not reserve work.',
            'The editorial workflow researches real sources, updates only for a substantive factual or reader-value improvement, preserves unchanged fields and links, and verifies the saved document and public page. Default: one automatic update per invoked run; skip uncertain cases. This API does not schedule or run the agent.',
            'For internal links, POST queries, optional types/source, and limit to /api/content/link-candidates. Query variations are supplied by the agent. Review snippets and matched fields; unmatched_queries means not represented in the bounded response, not necessarily absent from the entire site.',
            'Immediately before publishing, POST selected targets (kind, slug, optional url) and optional source to /api/content/validate-links. Use returned canonical paths only for valid targets. Both discovery POSTs require content:read and are read-only. Native renames may invalidate a formerly discovered kind/slug.',
            'Insert contextual anchors using sections[].links with paragraph index and character start/end offsets. Preserve existing links, avoid overlapping spans and self-links, and send the complete updated sections array when patching.',
            'For updates and deletes, GET the current document first using Accept-Encoding: identity to preserve its strong ETag through proxies. Send that quoted ETag exactly in If-Match. A missing precondition returns 428; a stale ETag returns 412. Re-read and reconcile before retrying.',
            'Support factual claims with verified sources and follow the selected workflow citation format. Editorial refresh uses contextual inline citations and a private research ledger, with sources=[] to omit a standalone public bibliography. Use the schema for required fields and allowed nested objects.',
            'Use the content routes above for all content types. Successful writes invalidate the tenant page cache. A duplicate kind/slug returns 409; validation errors return 422; absent content returns 404.',
            'Only create or update content when authorized by the owner. Never copy agent credentials into documents, citations, logs, or public pages.',
        ],
        references=['/docs', '/openapi.json', '/api/agent/schema',
                    'docs/pythoncontent/content-types.md', 'docs/pythoncontent/editing-api.md',
                    'workflows/editorial-refresh.md', 'workflows/internal-link-building.md',
                    'workflows/wikidata.md'],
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
