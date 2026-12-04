"""Read-authorized Wikidata quick facts; biography changes use the editing API."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path

from pythoncontent.agent_auth import require_content_read_key
from pythoncontent.link_discovery_api import NoStoreRoute
from pythoncontent.wikidata import (WikidataNotFound, WikidataResponse, WikidataService,
                                    WikidataTimeout, WikidataUnavailable, WikidataUpstreamError)

router = APIRouter(prefix='/api/wikidata', tags=['Wikidata facts'], route_class=NoStoreRoute)
Reader = Annotated[object, Depends(require_content_read_key)]
Qid = Annotated[str, Path(pattern=r'^[Qq][1-9][0-9]{0,14}$', max_length=16)]


def get_wikidata_service():
    return WikidataService()


@router.get('/{qid}', response_model=WikidataResponse, response_model_exclude_none=True)
def wikidata_facts(qid: Qid, reader: Reader,
                   service: Annotated[WikidataService, Depends(get_wikidata_service)]):
    try:
        return service.lookup(qid.upper())
    except WikidataNotFound:
        raise HTTPException(404, 'Wikidata entity not found') from None
    except WikidataTimeout:
        raise HTTPException(504, 'Wikidata request timed out') from None
    except WikidataUnavailable:
        raise HTTPException(503, 'Wikidata is temporarily unavailable') from None
    except WikidataUpstreamError:
        raise HTTPException(502, 'Wikidata returned an invalid response') from None
