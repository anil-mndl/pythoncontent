"""Stable image delivery and authenticated S3 uploads for tenant biographies."""

from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pythoncontent.rendering import templates
from starlette.concurrency import run_in_threadpool

from pythoncontent.content_schema import BiographyDocument
from pythoncontent.editing_api import commit_document, editable_document, get_document, require_api_key
from pythoncontent.media_keys import assert_document_image_ownership
from pythoncontent.s3_images import ImageTooLarge, InvalidImage, S3NotConfigured, S3Unavailable, UnsupportedImage

router = APIRouter()
upload_router = APIRouter(prefix='/api/biographies', tags=['Images'], dependencies=[Depends(require_api_key)])
Variant = Literal['original', 'card', 'detail']


def image_error(error: Exception) -> HTTPException:
    code = {S3NotConfigured:503, S3Unavailable:502, ImageTooLarge:413,
            UnsupportedImage:415, InvalidImage:422}[type(error)]
    return HTTPException(code, str(error))


@upload_router.post('/{slug}/images/upload', response_model=BiographyDocument,
                    response_model_exclude_none=True,
                    openapi_extra={'requestBody':{'required':True,'content':{
                        mime:{'schema':{'type':'string','format':'binary'}}
                        for mime in ('image/jpeg','image/png','image/webp')}}})
async def upload_image(request: Request, response: Response, slug: str,
                       alt: str = Query(min_length=1, max_length=500),
                       caption: str | None = Query(default=None, min_length=1, max_length=2000),
                       use_as_cover: bool = True,
                       if_match: Annotated[str | None, Header()] = None):
    document = editable_document(request, slug, if_match)
    service = request.app.state.image_storage
    content_type = request.headers.get('content-type', '').split(';', 1)[0].strip().lower()
    if content_type not in {'image/jpeg','image/png','image/webp'}:
        raise HTTPException(415, 'Only JPEG, PNG, and WebP images are supported')
    limit = service.settings.max_upload_bytes
    length = request.headers.get('content-length')
    if length is not None:
        try:
            declared = int(length)
        except ValueError:
            raise HTTPException(400, 'Invalid Content-Length') from None
        if declared < 0:
            raise HTTPException(400, 'Invalid Content-Length')
        if declared > limit:
            raise HTTPException(413, 'Image upload exceeds the byte limit')
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, 'Image upload exceeds the byte limit')
        body.extend(chunk)
    try:
        entry = await run_in_threadpool(service.upload, request.state.tenant.id, slug,
                                       bytes(body), content_type, alt, caption)
    except (S3NotConfigured, S3Unavailable, ImageTooLarge, UnsupportedImage, InvalidImage) as error:
        raise image_error(error) from None
    document.setdefault('images', []).append(entry)
    if use_as_cover:
        document['cover'] = entry['image']
    try:
        return await run_in_threadpool(commit_document, request, response, slug, document, if_match)
    except Exception:
        await run_in_threadpool(service.discard, entry)
        raise


def image_redirect(request: Request, asset: dict, variant: Variant):
    if asset['kind'] == 'monogram':
        raise HTTPException(404, 'Image not found')
    if asset['kind'] == 'image':
        url = asset['src']
    else:
        try:
            assert_document_image_ownership({'cover':asset}, request.state.tenant.id)
        except ValueError:
            raise HTTPException(404, 'Image not found') from None
        try:
            url = request.app.state.image_storage.url(request.state.tenant.id, asset, variant)
        except (S3NotConfigured, S3Unavailable, InvalidImage) as error:
            raise image_error(error) from None
    return RedirectResponse(url, status_code=307, headers={'Cache-Control':'private, no-store'})


@router.get('/media/biographies/{slug}/cover', name='biography_cover_image', include_in_schema=False)
def cover_image(request: Request, slug: str, variant: Variant = 'original'):
    return image_redirect(request, get_document(request,slug)['cover'], variant)


@router.get('/media/biographies/{slug}/images/{image_id}', name='biography_gallery_image', include_in_schema=False)
def gallery_image(request: Request, slug: str, image_id: str, variant: Variant = 'original'):
    document = get_document(request,slug)
    item = next((item for item in document.get('images', []) if item['id'] == image_id), None)
    if item is None:
        raise HTTPException(404, 'Image not found')
    return image_redirect(request, item['image'], variant)


@router.get('/media/biographies/{slug}/related/{related_slug}', name='biography_related_image', include_in_schema=False)
def related_image(request: Request, slug: str, related_slug: str, variant: Variant = 'original'):
    document = get_document(request,slug)
    item = next((item for item in document['related'] if item['slug'] == related_slug), None)
    if item is None:
        raise HTTPException(404, 'Image not found')
    return image_redirect(request, item['cover'], variant)


@router.get('/biography/{slug}/images', name='biography_images', response_class=HTMLResponse, include_in_schema=False)
def biography_images(request: Request, slug: str):
    story = request.state.database.get_by_slug(slug)
    if story is None:
        return templates.TemplateResponse(request=request, name='not_found.html', status_code=404)
    return templates.TemplateResponse(request=request, name='biography_images.html', context={'story':story,'mode':'images'})
