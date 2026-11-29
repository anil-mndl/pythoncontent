"""Type-selected detail rendering and parent-scoped public image delivery."""

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pythoncontent.rendering import templates

from pythoncontent.catalog import category_slug
from pythoncontent.media_routes import Variant, image_redirect

router = APIRouter()
templates.env.filters['category_slug'] = category_slug
CONTENT_TEMPLATES = {'biography':'biography.html','article':'article.html','product':'product.html'}


def content_record(request: Request, kind: str, slug: str) -> dict:
    if kind not in CONTENT_TEMPLATES:
        raise HTTPException(404,'Content type not found')
    # Preserve the existing biography-only interface for callers and repositories.
    document = (request.state.database.get_by_slug(slug) if kind=='biography'
                else request.state.database.get_content(kind,slug))
    if document is None or document['kind'] != kind:
        raise HTTPException(404,'Content not found')
    return document


def render_detail(request: Request, kind: str, slug: str) -> HTMLResponse:
    try:
        story = content_record(request,kind,slug)
    except HTTPException as error:
        if error.status_code != 404:
            raise
        lookup = getattr(request.state.database, 'get_alias', None)
        alias = lookup(request.url.path) if lookup is not None else None
        if alias is not None and (alias['kind'], alias['slug']) != (kind, slug):
            return RedirectResponse(request.url_for('content_detail', **alias), status_code=301)
        missing_template = 'not_found.html' if kind == 'biography' else 'content_not_found.html'
        return templates.TemplateResponse(request=request,name=missing_template,status_code=404,
                                          context={'kind':kind})
    return templates.TemplateResponse(request=request,name=CONTENT_TEMPLATES[kind],context={'story':story})


@router.get('/media/content/{kind}/{slug}/cover',name='content_cover_image',include_in_schema=False)
def content_cover_image(request: Request, kind: str, slug: str, variant: Variant='original'):
    return image_redirect(request,content_record(request,kind,slug)['cover'],variant)


@router.get('/media/content/{kind}/{slug}/images/{image_id}',name='content_gallery_image',include_in_schema=False)
def content_gallery_image(request: Request, kind: str, slug: str, image_id: str, variant: Variant='original'):
    data = content_record(request,kind,slug)
    item = next((item for item in data.get('images',[]) if item['id']==image_id),None)
    if item is None:
        raise HTTPException(404,'Image not found')
    return image_redirect(request,item['image'],variant)


@router.get('/media/content/{kind}/{slug}/related/{related_kind}/{related_slug}',name='content_related_image',include_in_schema=False)
def content_related_image(request: Request, kind: str, slug: str, related_kind: str, related_slug: str,
                          variant: Variant='original'):
    data = content_record(request,kind,slug)
    item = next((item for item in data.get('related',[])
                 if item.get('kind','biography')==related_kind and item['slug']==related_slug),None)
    if item is None:
        raise HTTPException(404,'Image not found')
    return image_redirect(request,item['cover'],variant)


# Register after all concrete application routes so this cannot claim categories,
# API paths, static pages, or the existing biography navigation routes.
@router.get('/{kind}/{slug}',name='content_detail',response_class=HTMLResponse,include_in_schema=False)
def content_detail(request: Request,kind: str,slug: str):
    return render_detail(request,kind,slug)
