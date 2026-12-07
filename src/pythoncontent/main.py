"""FastAPI entry point for the new Python project."""

from contextlib import asynccontextmanager
import asyncio
import os
from pathlib import Path
from types import MappingProxyType
from urllib.parse import quote, urlencode

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError

from pythoncontent.catalog import CatalogPage, PAGE_SIZE, SortOrder, category_slug, pagination_numbers
from pythoncontent.content_schema import BiographyDocument
from pythoncontent.config import load_environment
from pythoncontent.content_versions import document_etag
from pythoncontent.editing_api import router as editing_router
from pythoncontent.runtime import create_runtime
from pythoncontent.site_runtime import SiteRuntimeRegistry
from pythoncontent.site_integrations import SiteIntegrations
from pythoncontent.rendering import templates
from pythoncontent.themes import get_theme
from pythoncontent.agent_keys import build_agent_key_store
from pythoncontent.agent_api import router as agent_router, public_router as agent_public_router
from pythoncontent.discovery_pages import router as discovery_router
from pythoncontent.legacy_frontend import router as legacy_frontend_router
from pythoncontent.public_pages import router as public_router
from pythoncontent.tenancy import TenantMiddleware, TenantRegistry
from pythoncontent.page_cache import PageCache, PageCacheMiddleware
from pythoncontent.cache_resources import CacheResources, CacheSettings
from pythoncontent.s3_images import S3Images, S3Settings
from pythoncontent.media_routes import router as media_router, upload_router
from pythoncontent.content_pages import render_detail, router as content_pages_router
from pythoncontent.content_api import router as content_api_router
from pythoncontent.link_discovery_api import router as link_discovery_router
from pythoncontent.editorial_api import router as editorial_router
from pythoncontent.wikidata_api import router as wikidata_router
from pythoncontent.content_listing import article_previews, router as content_listing_router

load_environment()

pages = APIRouter()
legacy_pages = APIRouter()


def catalog_not_found(request: Request, title: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request, name="catalog_not_found.html", status_code=404,
        context={"title":title},
    )


def catalog_context(request: Request, *, mode: str, query: str = "", category: str | None = None,
                    page: int = 1, sort: SortOrder = "name", page_size: int = PAGE_SIZE, categories=None) -> dict | HTMLResponse:
    repository = request.state.database
    if categories is None:
        categories = repository.category_counts()
    if category is not None and category not in {item.name for item in categories}:
        return catalog_not_found(request,"Category not found")
    prompt = mode == "search" and not query and category is None
    if prompt:
        results = CatalogPage([],0,page,page_size)
    elif mode == 'home' and hasattr(repository, 'browse_recent'):
        results = repository.browse_recent(page_size=page_size)
    else:
        results = repository.browse(query=query, category=category, page=page, page_size=page_size, sort=sort)
    if page > results.pages:
        return catalog_not_found(request,"Page not found")
    return {
        "mode":mode, "query":query, "category":category, "categories":categories,
        "sort":sort, "results":results, "stories":results.items,
        "prompt":prompt, "page_numbers":pagination_numbers(results),
    }


@pages.get("/", response_class=HTMLResponse, include_in_schema=False)
def index(request: Request, q: str = Query(default="",max_length=200),
          category: str = Query(default="All",max_length=50)):
    if q.strip() or category != "All":
        return RedirectResponse("/search?"+urlencode({"q":q.strip(),**({"category":category} if category != "All" else {})}),status_code=302)
    context = catalog_context(request,mode="home",page_size=20 if hasattr(request.state.database, 'browse_recent') else 9)
    context['articles'] = article_previews(request.state.database)
    home_sections = getattr(request.state.database, 'home_sections', None)
    if home_sections is not None:
        context['home'] = home_sections()
    return templates.TemplateResponse(request=request,name="index.html",context=context)


@pages.get("/biography", response_class=HTMLResponse, include_in_schema=False)
def biography_index(request: Request, page: int = Query(default=1,ge=1,le=100000),
                    sort: SortOrder = "name"):
    context = catalog_context(request,mode="index",page=page,sort=sort)
    if isinstance(context,HTMLResponse):
        return context
    return templates.TemplateResponse(request=request,name="catalog.html",context=context)


@pages.get("/search", response_class=HTMLResponse, include_in_schema=False)
def search(request: Request, q: str = Query(default="",max_length=200),
           category: str = Query(default=""),
           page: int = Query(default=1,ge=1,le=100000), sort: SortOrder = "name"):
    context = catalog_context(request,mode="search",query=q.strip(),category=category or None,page=page,sort=sort)
    if isinstance(context,HTMLResponse):
        return context
    return templates.TemplateResponse(request=request,name="catalog.html",context=context)


@pages.get("/categories", response_class=HTMLResponse, include_in_schema=False)
def category_index(request: Request):
    return templates.TemplateResponse(request=request,name="categories.html",context={
        "categories":request.state.database.category_counts(),
    })


@pages.get("/category/{slug}", response_class=HTMLResponse, include_in_schema=False)
def category_page(request: Request, slug: str, page: int = Query(default=1,ge=1,le=100000),
                  sort: SortOrder = "name"):
    categories = request.state.database.category_counts()
    selected = next((item for item in categories if item.slug == slug),None)
    if selected is None:
        lookup = getattr(request.state.database, 'get_category_alias', None)
        target = lookup(slug) if lookup is not None else None
        if target is not None:
            query = request.url.query
            path = '/category/' + quote(target, safe='')
            return RedirectResponse(path + ('?' + query if query else ''), status_code=301)
        return catalog_not_found(request,"Category not found")
    context = catalog_context(request,mode="category",category=selected.name,page=page,sort=sort,categories=categories)
    if isinstance(context,HTMLResponse):
        return context
    return templates.TemplateResponse(request=request,name="catalog.html",context=context)


@pages.get("/biography/{slug}", response_class=HTMLResponse, include_in_schema=False)
def biography(request: Request, slug: str) -> HTMLResponse:
    return render_detail(request,"biography",slug)


@pages.get("/api/biographies/{slug}", response_model=BiographyDocument, response_model_exclude_none=True)
def biography_document(request: Request, response: Response, slug: str) -> dict:
    document = request.state.database.get_by_slug(slug)
    if document is None:
        raise HTTPException(status_code=404, detail="Biography not found")
    response.headers["ETag"] = document_etag(document)
    return document


@pages.get("/health")
def health(request: Request) -> dict[str, str]:
    try:
        if not request.state.database.ping():
            raise RuntimeError('Database ping failed')
    except Exception:
        raise HTTPException(503, 'Database is unavailable') from None
    return {"status": "ok", "database": request.state.database.backend}



@legacy_pages.get('/{legacy_path:path}', include_in_schema=False)
def legacy_content_path(request: Request, legacy_path: str):
    lookup = getattr(request.state.database, 'get_alias', None)
    alias = lookup('/' + legacy_path) if lookup is not None else None
    if alias is None:
        raise HTTPException(404, 'Not found')
    return RedirectResponse(request.url_for('content_detail', kind=alias['kind'], slug=alias['slug']), status_code=301)


def create_app(*, tenants=None, site_runtimes=None, environ=None):
    """Build an application with immutable site services, never switch globals."""
    env = dict(os.environ if environ is None else environ)
    # Validate the complete allocation before creating any database pools.
    settings = CacheSettings.from_environment(env)
    resources = getattr(site_runtimes, 'cache_resources', None)
    if resources is not None:
        explicit = any(key in env for key in ('CACHE_MEMORY_MAX_BYTES', 'PAGE_CACHE_MAX_BYTES', 'CONTENT_CACHE_MAX_BYTES', 'CONTENT_CACHE_DISK_MAX_BYTES'))
        if explicit and settings != resources.settings:
            raise ValueError('Cache settings must match supplied site runtime cache settings')
    else:
        resources = CacheResources(settings)

    if tenants is None:
        value = env.get('TENANTS', '').strip()
        tenants = TenantRegistry.from_json(value) if value else TenantRegistry.from_json(
            '[{"id":"default","name":"pythoncontent","domains":["localhost","127.0.0.1","::1","testserver"]}]')
    if site_runtimes is not None:
        for tenant in tenants.tenants:
            cache = getattr(site_runtimes.get(tenant.id).database, '_public_cache', None)
            if cache is not None and getattr(cache, 'resources', None) is not resources:
                raise ValueError('Supplied cached repositories must share application cache resources')
    integrations = MappingProxyType({
        tenant.id: SiteIntegrations.for_theme(tenant.theme)
        for tenant in tenants.tenants
    })
    legacy_runtime = None
    if site_runtimes is None:
        # Keep the explicitly selected legacy mock harness usable. Real sites
        # always resolve their own startup-owned database/key-store binding.
        if env.get('DATABASE_BACKEND') == 'mock' and all(
                tenant.database_env_prefix is None for tenant in tenants.tenants):
            legacy_runtime = create_runtime(env, cache_resources=resources)
        else:
            site_runtimes = SiteRuntimeRegistry.from_environment(tenants, env, cache_resources=resources)

    @asynccontextmanager
    async def lifespan(application):
        try:
            warm_public = getattr(site_runtimes, 'warm_public_caches', None)
            if warm_public is not None:
                # Pay the one-time relational conversion before readiness,
                # instead of making the first visitor rebuild every biography.
                warming = asyncio.create_task(asyncio.to_thread(warm_public))
                try:
                    await asyncio.shield(warming)
                except asyncio.CancelledError:
                    await asyncio.gather(warming, return_exceptions=True)
                    raise
            yield
        finally:
            tasks = tuple(getattr(application.state, 'page_cache_tasks', ()))
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if site_runtimes is not None:
                site_runtimes.close()
            elif legacy_runtime.engine is not None:
                legacy_runtime.engine.dispose()

    application = FastAPI(title='pythoncontent', version='0.1.0', lifespan=lifespan)
    application.state.tenants = tenants
    application.state.site_integrations = integrations
    application.state.site_runtimes = site_runtimes
    application.state.owner_keys = (
        None if legacy_runtime is not None and environ is None else MappingProxyType({
            tenant.api_key_env: env.get(tenant.api_key_env, '').strip() for tenant in tenants.tenants
        })
    )
    if site_runtimes is not None:
        first = site_runtimes.get(tenants.tenants[0].id)
        application.state.database = first.database
        application.state.agent_keys = first.agent_keys
    else:
        application.state.database = legacy_runtime.repository
        application.state.agent_keys = build_agent_key_store(legacy_runtime.repository)
    application.state.asset_version = get_theme('editorial').version
    application.state.cache_resources = resources
    application.state.page_cache = PageCache.from_environment({**env, 'PAGE_CACHE_MAX_BYTES':str(resources.settings.page_max_bytes)})
    application.state.image_storage = S3Images(S3Settings.from_environment())
    application.add_middleware(PageCacheMiddleware)
    application.add_middleware(TenantMiddleware)

    @application.exception_handler(SQLAlchemyError)
    async def database_unavailable(request, error):
        return JSONResponse({'detail':'Site database is unavailable'}, status_code=503)

    for router in (legacy_frontend_router, discovery_router, public_router, content_listing_router, editing_router, upload_router,
                   link_discovery_router, editorial_router, wikidata_router, content_api_router, agent_router, agent_public_router, media_router):
        application.include_router(router)
    application.mount('/static', StaticFiles(directory=Path(__file__).resolve().parent / 'static'), name='static')
    application.include_router(pages)
    application.include_router(content_pages_router)
    application.include_router(legacy_pages)
    return application


app = create_app()
