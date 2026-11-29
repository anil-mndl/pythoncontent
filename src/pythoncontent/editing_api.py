"""Authenticated REST editing of complete, validated biography documents."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ValidationError, create_model

from pythoncontent.catalog import SortOrder
from pythoncontent.content_schema import (
    BiographyCard, BiographyDocument, Fact, GalleryImage, Payload, Section, Source, Tag,
    TimelineEntry, Video, validated_document,
)
from pythoncontent.content_versions import (
    ContentAlreadyExists, ContentNotFound, ContentPreconditionFailed, document_etag,
)

from pythoncontent.media_keys import assert_document_image_ownership
from pythoncontent.agent_auth import require_content_key

api_key = APIKeyHeader(name="X-API-Key", auto_error=False, scheme_name="ContentApiKey")


def require_api_key(request: Request, supplied: Annotated[str | None, Depends(api_key)]) -> None:
    require_content_key(request, supplied)


router = APIRouter(
    prefix="/api/biographies", tags=["Content editing"],
    dependencies=[Depends(require_api_key)],
)


def partial_model(model: type[BaseModel], *, exclude: set[str] | None = None):
    """Expose typed optional fields; validate the complete result before storage."""
    fields = {}
    for name, field in model.model_fields.items():
        if name in (exclude or set()):
            continue
        annotation = field.annotation
        if field.metadata:
            annotation = Annotated[annotation, *field.metadata]
        fields[name] = (annotation | None, None)
    return create_model(f"{model.__name__}Patch", __base__=Payload, **fields)


BiographyPatch = partial_model(BiographyDocument, exclude={"slug", "kind", "schema_version"})


class BiographyListing(Payload):
    items: list[BiographyCard]
    total: int
    page: int
    pages: int


def get_document(request: Request, slug: str) -> dict:
    data = request.state.database.get_by_slug(slug)
    if data is None:
        raise HTTPException(404, "Biography not found")
    return data


def editable_document(request: Request, slug: str, if_match: str | None) -> dict:
    data = get_document(request, slug)
    if if_match is None:
        raise HTTPException(428, "If-Match is required; read the current biography ETag first")
    if if_match != document_etag(data):
        raise HTTPException(412, "Biography has changed; read its current ETag and retry")
    return data


def commit_document(request: Request, response: Response, slug: str, data: dict, if_match: str) -> dict:
    previous = get_document(request, slug)
    try:
        payload = validated_document(data)
    except ValidationError as error:
        raise HTTPException(422, detail=error.errors(include_context=False, include_url=False)) from error
    check_image_ownership(payload, request.state.tenant.id)
    try:
        saved = request.state.database.replace(slug, payload, expected_etag=if_match)
    except ContentNotFound as error:
        raise HTTPException(404, "Biography not found") from error
    except ContentPreconditionFailed as error:
        raise HTTPException(412, "Biography has changed; read its current ETag and retry") from error
    request.app.state.page_cache.invalidate_content(request.state.tenant.id, previous, saved)
    response.headers["ETag"] = document_etag(saved)
    return saved


def check_image_ownership(data: dict, tenant_id: str) -> None:
    try:
        assert_document_image_ownership(data, tenant_id)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None


@router.get("", response_model=BiographyListing, response_model_exclude_none=True)
def list_biographies(request: Request, q: str = Query(default="", max_length=200),
                     category: str | None = None, page: int = Query(default=1, ge=1, le=100000),
                     sort: SortOrder = "name"):
    results = request.state.database.browse(query=q.strip(), category=category, page=page, sort=sort)
    return {"items": results.items, "total": results.total, "page": results.page, "pages": results.pages}


@router.post("", status_code=201, response_model=BiographyDocument, response_model_exclude_none=True)
def create_biography(request: Request, response: Response, document: BiographyDocument):
    payload = document.model_dump(mode="json", exclude_none=True)
    check_image_ownership(payload, request.state.tenant.id)
    try:
        data = request.state.database.create(payload)
    except ContentAlreadyExists as error:
        raise HTTPException(409, "A biography already has this slug") from error
    request.app.state.page_cache.invalidate_content(request.state.tenant.id, None, data)
    response.headers["ETag"] = document_etag(data)
    response.headers["Location"] = f"/api/biographies/{data['slug']}"
    return data


@router.put("/{slug}", response_model=BiographyDocument, response_model_exclude_none=True)
def replace_biography(request: Request, response: Response, slug: str, document: BiographyDocument,
                      if_match: Annotated[str | None, Header()] = None):
    editable_document(request, slug, if_match)
    if document.slug != slug:
        raise HTTPException(409, "The document slug must match the URL")
    return commit_document(request, response, slug, document.model_dump(mode="json", exclude_none=True), if_match)


@router.patch("/{slug}", response_model=BiographyDocument, response_model_exclude_none=True)
def patch_biography(request: Request, response: Response, slug: str, patch: BiographyPatch,
                    if_match: Annotated[str | None, Header()] = None):
    data = editable_document(request, slug, if_match)
    data.update(patch.model_dump(mode="json", exclude_unset=True))
    return commit_document(request, response, slug, data, if_match)


def get_item(data: dict, collection: str, index: int) -> dict:
    if index >= len(data[collection]):
        raise HTTPException(404, "Collection item not found")
    return data[collection][index]


def register_collection(collection: str, item_model: type[BaseModel]) -> None:
    """Register concrete typed routes so every collection has its own API schema."""
    item_patch = partial_model(item_model)
    collection_path = "/{slug}/" + collection
    item_path = collection_path + "/{index}"

    def read_collection(request: Request, response: Response, slug: str):
        data = get_document(request, slug)
        response.headers["ETag"] = document_etag(data)
        return data[collection]

    def read_item(request: Request, response: Response, slug: str, index: Annotated[int, Path(ge=0)]):
        data = get_document(request, slug)
        item = get_item(data, collection, index)
        response.headers["ETag"] = document_etag(data)
        return item

    def replace_collection(request: Request, response: Response, slug: str, items: list[item_model],
                           if_match: Annotated[str | None, Header()] = None):
        data = editable_document(request, slug, if_match)
        data[collection] = [item.model_dump(mode="json", exclude_none=True) for item in items]
        return commit_document(request, response, slug, data, if_match)

    def append_item(request: Request, response: Response, slug: str, item: item_model,
                    if_match: Annotated[str | None, Header()] = None):
        data = editable_document(request, slug, if_match)
        data[collection].append(item.model_dump(mode="json", exclude_none=True))
        return commit_document(request, response, slug, data, if_match)

    def replace_item(request: Request, response: Response, slug: str, index: Annotated[int, Path(ge=0)],
                     item: item_model, if_match: Annotated[str | None, Header()] = None):
        data = editable_document(request, slug, if_match)
        get_item(data, collection, index)
        data[collection][index] = item.model_dump(mode="json", exclude_none=True)
        return commit_document(request, response, slug, data, if_match)

    def patch_item(request: Request, response: Response, slug: str, index: Annotated[int, Path(ge=0)],
                   patch: item_patch, if_match: Annotated[str | None, Header()] = None):
        data = editable_document(request, slug, if_match)
        item = get_item(data, collection, index)
        item.update(patch.model_dump(mode="json", exclude_unset=True))
        return commit_document(request, response, slug, data, if_match)

    def delete_item(request: Request, response: Response, slug: str, index: Annotated[int, Path(ge=0)],
                    if_match: Annotated[str | None, Header()] = None):
        data = editable_document(request, slug, if_match)
        get_item(data, collection, index)
        del data[collection][index]
        return commit_document(request, response, slug, data, if_match)

    operations = [
        (collection_path, "GET", read_collection, list[item_model]),
        (item_path, "GET", read_item, item_model),
        (collection_path, "PUT", replace_collection, BiographyDocument),
        (collection_path, "POST", append_item, BiographyDocument),
        (item_path, "PUT", replace_item, BiographyDocument),
        (item_path, "PATCH", patch_item, BiographyDocument),
        (item_path, "DELETE", delete_item, BiographyDocument),
    ]
    for path, method, endpoint, model in operations:
        router.add_api_route(
            path, endpoint, methods=[method], response_model=model, response_model_exclude_none=True,
            name=f"{endpoint.__name__}_{collection}", summary=f"{endpoint.__name__.replace('_', ' ').title()} ({collection})",
        )


for collection, model in {
    "facts": Fact, "sections": Section, "sources": Source, "related": BiographyCard,
    "tags": Tag, "videos": Video, "timeline": TimelineEntry, "images": GalleryImage,
}.items():
    register_collection(collection, model)
