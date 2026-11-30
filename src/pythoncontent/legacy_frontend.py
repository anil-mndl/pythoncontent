"""Public URL compatibility for the Laravel frontend and crawler discovery.

Register before discovery routes, the static mount, and generic content routes.
All content comes from the request's public, site-scoped repository projection.
"""

from urllib.parse import quote, urlencode
from xml.etree.ElementTree import Element, SubElement, tostring

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from pythoncontent.catalog import SortOrder, category_slug
from pythoncontent.discovery import fact_values
from pythoncontent.discovery_pages import fact_page, missing, render_collection
from pythoncontent.legacy_urls import FactAliases
from pythoncontent.themes import get_theme

router = APIRouter()

CORONAVIRUS_TAGS = frozenset({
    'coronavirus-status-diagnosed',
    'coronavirus-status-recovered',
    'coronavirus-status-deceased',
})
POLICY_SLUGS = frozenset({'terms-of-use', 'privacy-policy'})
SITEMAP_NAMESPACE = 'http://www.sitemaps.org/schemas/sitemap/0.9'


@router.get('/search/results', include_in_schema=False, name='legacy_frontend_search')
def legacy_search(request: Request):
    has_query = 'q' in request.query_params
    parameters = [
        ('q' if key == 's' else key, value)
        for key, value in request.query_params.multi_items()
        if key != 's' or not has_query
    ]
    query = urlencode(parameters)
    return RedirectResponse('/search' + ('?' + query if query else ''), status_code=301)


def biography_redirect(request: Request, slug: str, suffix: str = ''):
    story = request.state.database.get_by_slug(slug)
    if story is None:
        return missing(request, 'Biography not found')
    return RedirectResponse('/biography/' + quote(story['slug'], safe='') + suffix, status_code=301)


@router.get('/biography/{slug}/gallery', include_in_schema=False)
def legacy_gallery(request: Request, slug: str):
    return biography_redirect(request, slug, '/images')


@router.get('/biography/{slug}/books', include_in_schema=False)
@router.get('/biography/{slug}/movies', include_in_schema=False)
def legacy_biography_collection(request: Request, slug: str):
    return biography_redirect(request, slug)


@router.get('/bio/{key}/{value}', response_class=HTMLResponse, include_in_schema=False,
            name='legacy_frontend_fact')
def legacy_fact(request: Request, key: str, value: str,
                page: int = Query(default=1, ge=1, le=100000), sort: SortOrder = 'name'):
    lookup = getattr(request.state.database, 'get_fact_alias', None)
    if lookup is None:
        aliases = FactAliases((key, text) for document in request.state.database.list_documents()
                              for _, text in fact_values(document, key))
        target = aliases.get(key, value)
    else:
        target = lookup(key, value)
    if target is not None:
        query = request.url.query
        path = '/bio/' + quote(key, safe='') + '/' + quote(target, safe='')
        return RedirectResponse(path + ('?' + query if query else ''), status_code=301)
    return fact_page(request, key, value, page, sort)


@router.get('/static/coronavirus', response_class=HTMLResponse, include_in_schema=False)
def coronavirus_collection(request: Request,
                           page: int = Query(default=1, ge=1, le=100000), sort: SortOrder = 'name'):
    documents = [document for document in request.state.database.list_documents()
                 if any(tag['slug'] in CORONAVIRUS_TAGS for tag in document.get('tags', []))]
    description = ('Explore biographies connected by the original coronavirus status topics.' if documents
                   else 'No biographies are currently available in this collection.')
    response = render_collection(request, 'Celebrities Identified with Coronavirus', description,
                                 documents, page, sort, fact_label='Coronavirus collection')
    response.headers['X-Robots-Tag'] = 'noindex, follow'
    return response


@router.get('/robots.txt', response_class=PlainTextResponse, include_in_schema=False)
def robots(request: Request):
    return PlainTextResponse('User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /admin/\n'
                             'Sitemap: ' + str(request.base_url) + 'sitemap.xml\n')


@router.get('/ads.txt', response_class=PlainTextResponse, include_in_schema=False)
def ads_txt(request: Request):
    path = get_theme(request.state.theme).templates / 'ads.txt'
    if not path.is_file():
        return PlainTextResponse('Not found', status_code=404)
    return PlainTextResponse(path.read_text(encoding='utf-8'))


@router.get('/sitemap', include_in_schema=False)
def legacy_sitemap():
    return RedirectResponse('/sitemap.xml', status_code=301)


@router.get('/sitemap.xml', include_in_schema=False)
def sitemap(request: Request):
    paths = dict.fromkeys(('/', '/biography', '/categories', '/tags', '/about', '/contact',
                          '/static/terms-of-use', '/static/privacy-policy'))
    for document in request.state.database.list_content():
        kind, slug = document['kind'], document['slug']
        if kind not in {'biography', 'article', 'product'}:
            continue
        path = ('/static/' if kind == 'article' and slug in POLICY_SLUGS else '/' + kind + '/') + quote(slug, safe='')
        paths[path] = document.get('updated', {}).get('date')
        if kind == 'biography':
            if document.get('category'):
                paths.setdefault('/category/' + quote(category_slug(document['category']), safe=''), None)
            for tag in document.get('tags', []):
                paths.setdefault('/tag/' + quote(tag['slug'], safe=''), None)

    root = Element('urlset', xmlns=SITEMAP_NAMESPACE)
    base = str(request.base_url).rstrip('/')
    for path, updated in paths.items():
        entry = SubElement(root, 'url')
        SubElement(entry, 'loc').text = base + path
        if updated:
            SubElement(entry, 'lastmod').text = updated
    return Response(tostring(root, encoding='utf-8', xml_declaration=True), media_type='application/xml')
