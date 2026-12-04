"""Read-authorized editorial refresh candidates without full-document reads."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.exc import SQLAlchemyError

from pythoncontent.agent_auth import require_content_read_key
from pythoncontent.content_schema import Slug
from pythoncontent.editorial_queue import EditorialQueue, RefreshCandidateRequest, RefreshCandidateResponse, RefreshKind
from pythoncontent.link_discovery_api import NoStoreRoute, canonical_origin

router = APIRouter(prefix='/api/content', tags=['Editorial refresh'], route_class=NoStoreRoute)
Reader = Annotated[object, Depends(require_content_read_key)]


@router.get('/refresh-candidates', response_model=RefreshCandidateResponse)
def refresh_candidates(request: Request, reader: Reader,
                       stale_days: Annotated[int, Query(ge=1, le=36500)] = 180,
                       limit: Annotated[int, Query(ge=1, le=100)] = 20,
                       kind: RefreshKind | None = None,
                       slug: Slug | None = None,
                       fresh: bool = False):
    if slug is not None and kind is None:
        raise HTTPException(422, 'A slug filter requires a kind')
    options = RefreshCandidateRequest(stale_days=stale_days, limit=limit, kind=kind, slug=slug)
    # Explicit freshness overrides whichever view GET middleware selected.
    # View selection and queue construction happen only after read authorization.
    try:
        repository = request.state.database
        view = getattr(repository, 'for_request' if fresh else 'for_public_request', None)
        if view is not None:
            repository = view()
        factory = getattr(repository, 'editorial_queue', None)
        queue = factory() if factory is not None else EditorialQueue([], popularity_available=False)
        return queue.candidates(**options.model_dump(), origin=canonical_origin(request))
    except SQLAlchemyError:
        raise HTTPException(503, 'Site database is unavailable') from None
