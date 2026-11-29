"""Generic content editing, validated against the document's declared type."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import ValidationError

from pythoncontent.content_schema import ArticleDocument, ContentDocument, ContentKind, ProductDocument, validated_document
from pythoncontent.content_versions import ContentAlreadyExists, ContentNotFound, ContentPreconditionFailed, document_etag
from pythoncontent.editing_api import BiographyPatch, check_image_ownership, partial_model, require_api_key

router = APIRouter(prefix='/api/content',tags=['Content'])
ArticlePatch = partial_model(ArticleDocument,exclude={'kind','slug','schema_version'})
ProductPatch = partial_model(ProductDocument,exclude={'kind','slug','schema_version'})
PatchDocument = BiographyPatch | ArticlePatch | ProductPatch
PATCH_MODELS = {'biography':BiographyPatch,'article':ArticlePatch,'product':ProductPatch}


@router.get('', dependencies=[Depends(require_api_key)])
def list_content(request: Request, kind: ContentKind | None = None,
                 q: str = Query(default='', max_length=200),
                 page: int = Query(default=1, ge=1, le=1000000),
                 page_size: int = Query(default=20, ge=1, le=100)):
    return request.state.database.list_content_summaries(kind=kind, query=q, page=page, page_size=page_size)


def current_document(request: Request,kind: str,slug: str) -> dict:
    data = request.state.database.get_content(kind,slug)
    if data is None:
        raise HTTPException(404,'Content not found')
    return data


def editable_content(request: Request,kind: str,slug: str,if_match: str | None) -> dict:
    data = current_document(request,kind,slug)
    if if_match is None:
        raise HTTPException(428,'If-Match is required; read the current content ETag first')
    if if_match != document_etag(data):
        raise HTTPException(412,'Content has changed; read its current ETag and retry')
    return data


def commit_content(request: Request,response: Response,kind: str,slug: str,data: dict,if_match: str) -> dict:
    previous = current_document(request, kind, slug)
    try:
        payload = validated_document(data)
    except ValidationError as error:
        raise HTTPException(422,detail=error.errors(include_context=False,include_url=False)) from error
    check_image_ownership(payload,request.state.tenant.id)
    try:
        saved = request.state.database.replace_content(kind,slug,payload,expected_etag=if_match)
    except ContentNotFound as error:
        raise HTTPException(404,'Content not found') from error
    except ContentPreconditionFailed as error:
        raise HTTPException(412,'Content has changed; read its current ETag and retry') from error
    request.app.state.page_cache.invalidate_content(request.state.tenant.id, previous, saved)
    response.headers['ETag'] = document_etag(saved)
    return saved


@router.post('',status_code=201,response_model=ContentDocument,response_model_exclude_none=True,
             dependencies=[Depends(require_api_key)])
def create_content(request: Request,response: Response,document: ContentDocument):
    data = document.model_dump(mode='json',exclude_none=True)
    check_image_ownership(data,request.state.tenant.id)
    try:
        saved = request.state.database.create_content(data)
    except ContentAlreadyExists as error:
        raise HTTPException(409,'Content already exists with this type and slug') from error
    request.app.state.page_cache.invalidate_content(request.state.tenant.id, None, saved)
    response.headers['ETag'] = document_etag(saved)
    response.headers['Location'] = f"/api/content/{saved['kind']}/{saved['slug']}"
    return saved


@router.get('/{kind}/{slug}',response_model=ContentDocument,response_model_exclude_none=True)
def read_content(request: Request,response: Response,kind: ContentKind,slug: str):
    data = current_document(request,kind,slug)
    response.headers['ETag'] = document_etag(data)
    return data


@router.put('/{kind}/{slug}',response_model=ContentDocument,response_model_exclude_none=True,
            dependencies=[Depends(require_api_key)])
def replace_content(request: Request,response: Response,kind: ContentKind,slug: str,document: ContentDocument,
                    if_match: Annotated[str | None,Header()]=None):
    editable_content(request,kind,slug,if_match)
    if document.kind != kind or document.slug != slug:
        raise HTTPException(409,'Document type and slug must match the URL')
    return commit_content(request,response,kind,slug,document.model_dump(mode='json',exclude_none=True),if_match)


@router.patch('/{kind}/{slug}',response_model=ContentDocument,response_model_exclude_none=True,
              dependencies=[Depends(require_api_key)])
def patch_content(request: Request,response: Response,kind: ContentKind,slug: str,patch: PatchDocument,
                  if_match: Annotated[str | None,Header()]=None):
    data = editable_content(request,kind,slug,if_match)
    try:
        fields = PATCH_MODELS[kind].model_validate(patch.model_dump(mode='json',exclude_unset=True))
    except ValidationError as error:
        raise HTTPException(422,detail=error.errors(include_context=False,include_url=False)) from error
    data.update(fields.model_dump(mode='json',exclude_unset=True))
    return commit_content(request,response,kind,slug,data,if_match)


@router.delete('/{kind}/{slug}', status_code=204, dependencies=[Depends(require_api_key)])
def delete_content(request: Request, kind: ContentKind, slug: str,
                   if_match: Annotated[str | None, Header()] = None):
    previous = editable_content(request, kind, slug, if_match)
    try:
        request.state.database.delete_content(kind, slug, expected_etag=if_match)
    except ContentNotFound as error:
        raise HTTPException(404, 'Content not found') from error
    except ContentPreconditionFailed as error:
        raise HTTPException(412, 'Content has changed; read its current ETag and retry') from error
    request.app.state.page_cache.invalidate_content(request.state.tenant.id, previous, None)
    return Response(status_code=204)
