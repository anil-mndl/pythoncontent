"""Read-authorized discovery and fresh validation for agent-authored links."""

import ipaddress
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from pythoncontent.agent_auth import require_content_read_key
from pythoncontent.link_discovery import CandidateRequest, CandidateResponse, LinkDiscovery, ValidationRequest, ValidationResponse


class NoStoreRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def no_store(request):
            try:
                response = await handler(request)
            except HTTPException as error:
                error.headers = {**(error.headers or {}), 'Cache-Control': 'no-store'}
                raise
            except RequestValidationError as error:
                response = await request_validation_exception_handler(request, error)
            response.headers['Cache-Control'] = 'no-store'
            return response
        return no_store


router = APIRouter(prefix='/api/content', tags=['Internal link discovery'], route_class=NoStoreRoute)
Reader = Annotated[object, Depends(require_content_read_key)]


def canonical_origin(request):
    for domain in request.state.tenant.domains:
        if domain in {'localhost', 'testserver'} or domain.endswith('.localhost'):
            continue
        try:
            if ipaddress.ip_address(domain).is_loopback:
                continue
        except ValueError:
            pass
        return 'https://' + ('[' + domain + ']' if ':' in domain else domain)
    return str(request.base_url).rstrip('/')


def discovery(repository):
    factory = getattr(repository, 'link_discovery', None)
    return factory() if factory is not None else LinkDiscovery(repository.list_content())


@router.post('/link-candidates', response_model=CandidateResponse)
def link_candidates(request: Request, body: CandidateRequest, reader: Reader):
    repository = request.state.database
    public_view = getattr(repository, 'for_public_request', None)
    if public_view is not None:
        repository = public_view()
    return discovery(repository).candidates(**body.model_dump(), origin=canonical_origin(request))


@router.post('/validate-links', response_model=ValidationResponse, response_model_exclude_none=True)
def validate_links(request: Request, body: ValidationRequest, reader: Reader):
    # Tenant middleware selects a fresh request view for this POST. All targets
    # share that single projection; never trust a supplied URL or stale cache.
    if not body.targets:
        return {'all_valid': True, 'results': []}
    return discovery(request.state.database).validate(**body.model_dump(), origin=canonical_origin(request))
