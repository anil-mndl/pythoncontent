import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from threading import Barrier
from types import SimpleNamespace

import pytest

from pythoncontent.page_cache import CachedPage, PageCache, PageCacheMiddleware


def key(tenant="alpha", host=b"alpha.test", path=b"/", query=b"", scheme="http"):
    return tenant, scheme, host, path, query


def page(body=b"page", headers=((b"content-type", b"text/html; charset=utf-8"),)):
    return CachedPage(200, headers, body)


def put(cache, cache_key, response=None):
    _, generation = cache.lookup(cache_key)
    return cache.store(cache_key, response or page(), generation)


def test_lookup_returns_immutable_response_until_monotonic_expiry():
    now = [10.0]
    cache = PageCache(ttl_seconds=5, clock=lambda: now[0])
    response = page()
    assert cache.lookup(key())[0] is None
    assert put(cache, key(), response)
    now[0] = 14.999
    assert cache.lookup(key())[0] == response
    with pytest.raises(FrozenInstanceError):
        response.body = b"changed"
    now[0] = 15.0
    assert cache.lookup(key())[0] is None


def test_page_copies_mutable_input_values():
    body = bytearray(b"body")
    header = bytearray(b"value")
    response = CachedPage(200, [(b"custom", header)], body)
    body[:] = b"edit"
    header[:] = b"other"
    assert response.body == b"body"
    assert response.headers == ((b"custom", b"value"),)


def test_lru_limit_promotes_reads():
    cache = PageCache(max_entries=2)
    assert put(cache, key(path=b"/one"))
    assert put(cache, key(path=b"/two"))
    assert cache.lookup(key(path=b"/one"))[0]
    assert put(cache, key(path=b"/three"))
    assert cache.lookup(key(path=b"/two"))[0] is None
    assert cache.lookup(key(path=b"/one"))[0]


def test_byte_limits_include_header_bytes_and_replacement_accounting():
    response = page(b"123", ((b"h", b"v"),))  # Five bytes per entry.
    key_bytes = len(b"alphahttpalpha.test/one")
    cache = PageCache(max_bytes=2 * (key_bytes + 5), max_page_bytes=5)
    assert put(cache, key(path=b"/one"), response)
    assert put(cache, key(path=b"/two"), response)
    assert put(cache, key(path=b"/one"), response)
    assert not put(cache, key(path=b"/big"), page(b"1234", ((b"h", b"v"),)))
    assert put(cache, key(path=b"/new"), response)
    assert cache.lookup(key(path=b"/two"))[0] is None
    assert cache.lookup(key(path=b"/one"))[0] == response
    assert cache.lookup(key(path=b"/new"))[0] == response
    assert not put(PageCache(max_bytes=4), key(), response)


def test_cache_byte_budget_includes_exact_url_and_tenant_bytes():
    response = page(b"123", ((b"h", b"v"),))
    cache = PageCache(max_bytes=40, max_page_bytes=5)
    assert put(cache, key(), response)
    assert not put(cache, key(query=b"unknown=" + b"x" * 40), response)
    assert cache.lookup(key())[0] == response
    assert put(cache, key(tenant="beta"), response)
    assert cache.lookup(key())[0] is None
    assert cache.lookup(key(tenant="beta"))[0] == response


def test_expired_entries_are_removed_before_lru_eviction():
    now = [0.0]
    cache = PageCache(ttl_seconds=5, max_entries=2, clock=lambda: now[0])
    put(cache, key(path=b"/old"))
    now[0] = 2
    put(cache, key(path=b"/live"))
    cache.lookup(key(path=b"/old"))
    now[0] = 5
    put(cache, key(path=b"/new"))
    assert cache.lookup(key(path=b"/live"))[0]


def test_invalidation_removes_all_tenant_variants_and_rejects_old_render():
    cache = PageCache()
    variants = [key(), key(host=b"alias.test"), key(query=b"q=x"), key(scheme="https")]
    generation = cache.lookup(key())[1]
    for variant in variants:
        assert put(cache, variant)
    assert put(cache, key(tenant="beta"))
    cache.invalidate_tenant("alpha")
    assert all(cache.lookup(variant)[0] is None for variant in variants)
    assert cache.lookup(key(tenant="beta"))[0]
    assert not cache.store(key(), page(), generation)
    assert put(cache, key())


def test_clear_rejects_outstanding_generations_including_uncached_tenants():
    cache = PageCache()
    generation = cache.lookup(key())[1]
    beta_generation = cache.lookup(key(tenant="beta"))[1]
    cache.invalidate_tenant("alpha")
    alpha_generation = cache.lookup(key())[1]
    put(cache, key())
    cache.clear()
    assert cache.lookup(key())[0] is None
    for cache_key, token in [(key(), generation), (key(), alpha_generation), (key(tenant="beta"), beta_generation)]:
        assert not cache.store(cache_key, page(), token)
    assert put(cache, key())


def test_concurrent_invalidation_rejects_all_outstanding_renders():
    cache = PageCache()
    ready = Barrier(9)
    invalidated = Barrier(9)

    def render(index):
        cache_key = key(query=str(index).encode())
        generation = cache.lookup(cache_key)[1]
        ready.wait()
        invalidated.wait()
        return cache.store(cache_key, page(), generation)

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(render, index) for index in range(8)]
        ready.wait()
        cache.invalidate_tenant("alpha")
        invalidated.wait()
        assert [future.result() for future in futures] == [False] * 8
    assert put(cache, key())


def test_zero_ttl_disables_stores():
    cache = PageCache(ttl_seconds=0)
    assert not put(cache, key())
    assert cache.lookup(key())[0] is None


@pytest.mark.parametrize("field,value", [
    ("ttl_seconds", -1), ("ttl_seconds", float("inf")), ("ttl_seconds", float("nan")),
    ("max_entries", 0), ("max_entries", 1.5), ("max_bytes", -1),
    ("max_page_bytes", 0), ("max_page_bytes", True),
])
def test_invalid_constructor_settings_fail(field, value):
    with pytest.raises(ValueError):
        PageCache(**{field: value})


def test_environment_configuration(monkeypatch):
    for suffix, value in [("TTL_SECONDS", "1.5"), ("MAX_ENTRIES", "2"), ("MAX_BYTES", "20"), ("MAX_PAGE_BYTES", "10")]:
        monkeypatch.setenv("PYTHONCONTENT_PAGE_CACHE_" + suffix, value)
    cache = PageCache.from_environment()
    assert cache.ttl_seconds == 1.5
    assert cache.max_entries == 2
    assert cache.max_bytes == 20
    assert cache.max_page_bytes == 10


@pytest.mark.parametrize("suffix,value", [
    ("TTL_SECONDS", "nan"), ("TTL_SECONDS", "inf"), ("TTL_SECONDS", "-1"),
    ("MAX_ENTRIES", "0"), ("MAX_BYTES", "2.5"), ("MAX_PAGE_BYTES", "no"),
])
def test_invalid_environment_configuration(monkeypatch, suffix, value):
    monkeypatch.setenv("PYTHONCONTENT_PAGE_CACHE_" + suffix, value)
    with pytest.raises(ValueError, match="PYTHONCONTENT_PAGE_CACHE_" + suffix):
        PageCache.from_environment()


def scope(cache, *, path="/", method="GET", headers=(), tenant="alpha", query=b"", scheme="http", raw_path=None):
    return {
        "type": "http", "path": path, "raw_path": raw_path or path.encode(),
        "method": method, "scheme": scheme, "query_string": query,
        "headers": [(b"host", b"alpha.test"), *headers],
        "state": {"tenant": SimpleNamespace(id=tenant)},
        "app": SimpleNamespace(state=SimpleNamespace(page_cache=cache)),
    }


def run(middleware, request_scope):
    messages = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        messages.append(message)

    asyncio.run(middleware(request_scope, receive, send))
    return messages


def diagnostic(messages):
    return dict(messages[0]["headers"]).get(b"x-page-cache")


def responder(headers=((b"content-type", b"text/html; charset=utf-8"),), status=200, chunks=(b"one", b"two"), after=None):
    calls = []

    async def app(request_scope, receive, send):
        calls.append(request_scope)
        await send({"type": "http.response.start", "status": status, "headers": list(headers)})
        for index, chunk in enumerate(chunks):
            await send({"type": "http.response.body", "body": chunk, "more_body": index < len(chunks) - 1})
        if after:
            after()

    return app, calls


def test_middleware_replays_chunks_as_one_body_and_preserves_duplicate_headers():
    cache = PageCache()
    headers = ((b"content-type", b"text/html"), (b"x-custom", b"one"), (b"x-custom", b"two"))
    app, calls = responder(headers=headers)
    middleware = PageCacheMiddleware(app)
    miss = run(middleware, scope(cache))
    hit = run(middleware, scope(cache))
    assert diagnostic(miss) == b"MISS"
    assert diagnostic(hit) == b"HIT"
    assert len(calls) == 1
    assert hit[0]["status"] == 200
    assert hit[0]["headers"] == [*headers, (b"x-page-cache", b"HIT")]
    assert hit[1]["body"] == b"onetwo"
    assert [message["body"] for message in miss[1:]] == [b"one", b"two"]
    from pythoncontent.themes import get_theme
    themed_key = key(scheme='http:editorial:' + get_theme('editorial').version)
    assert b"MISS" not in [value for name, value in cache.lookup(themed_key)[0].headers]


@pytest.mark.parametrize("headers", [
    ((b"cookie", b"session=x"),), ((b"authorization", b"Bearer x"),), ((b"x-api-key", b"x"),),
    ((b"cache-control", b"public, no-cache"),), ((b"cache-control", b"no-store"),),
    ((b"cache-control", b"max-age=0"),), ((b"pragma", b"no-cache"),),
])
def test_request_bypass_never_reads_or_overwrites_cached_page(headers):
    cache = PageCache()
    put(cache, key(), page(b"existing"))
    app, calls = responder()
    messages = run(PageCacheMiddleware(app), scope(cache, headers=headers))
    assert diagnostic(messages) == b"BYPASS"
    assert len(calls) == 1
    assert cache.lookup(key())[0].body == b"existing"


@pytest.mark.parametrize("extra", [
    (b"set-cookie", b"x=1"), (b"vary", b"Accept-Language"),
    (b"cache-control", b"private"), (b"cache-control", b"public, no-cache"),
    (b"cache-control", b"no-store"),
])
def test_uncacheable_response_headers_bypass(extra):
    cache = PageCache()
    app, calls = responder(headers=((b"content-type", b"text/html"), extra))
    middleware = PageCacheMiddleware(app)
    assert diagnostic(run(middleware, scope(cache))) == b"BYPASS"
    run(middleware, scope(cache))
    assert len(calls) == 2
    assert cache.lookup(key())[0] is None


@pytest.mark.parametrize("status", [201, 302, 404, 500])
def test_non_200_responses_bypass(status):
    cache = PageCache()
    app, _ = responder(status=status)
    assert diagnostic(run(PageCacheMiddleware(app), scope(cache))) == b"BYPASS"
    assert cache.lookup(key())[0] is None


def test_non_html_and_disabled_cache_bypass():
    app, _ = responder(headers=((b"content-type", b"application/json"),))
    assert diagnostic(run(PageCacheMiddleware(app), scope(PageCache()))) == b"BYPASS"
    app, _ = responder()
    assert diagnostic(run(PageCacheMiddleware(app), scope(PageCache(ttl_seconds=0)))) == b"BYPASS"


@pytest.mark.parametrize("path", ["/api/documents", "/docs", "/health", "/static/app.js", "/biography-private", "/unlisted"])
def test_nonpublic_paths_do_not_receive_diagnostics(path):
    cache = PageCache()
    app, calls = responder()
    middleware = PageCacheMiddleware(app)
    assert diagnostic(run(middleware, scope(cache, path=path))) is None
    run(middleware, scope(cache, path=path))
    assert len(calls) == 2


@pytest.mark.parametrize("path", ["/", "/biography", "/categories", "/search", "/tags", "/about", "/contact", "/static/terms-of-use", "/static/privacy-policy", "/biography/slug", "/category/slug", "/tag/slug", "/bio/slug", "/video/slug"])
def test_public_paths_are_cached(path):
    cache = PageCache()
    app, calls = responder()
    middleware = PageCacheMiddleware(app)
    assert diagnostic(run(middleware, scope(cache, path=path))) == b"MISS"
    assert diagnostic(run(middleware, scope(cache, path=path))) == b"HIT"
    assert len(calls) == 1


@pytest.mark.parametrize("method", ["HEAD", "POST", "PUT", "DELETE"])
def test_non_get_public_requests_bypass(method):
    cache = PageCache()
    app, _ = responder()
    assert diagnostic(run(PageCacheMiddleware(app), scope(cache, method=method))) == b"BYPASS"
    assert cache.lookup(key())[0] is None


def test_oversized_stream_is_forwarded_but_not_cached():
    cache = PageCache(max_page_bytes=40)
    app, calls = responder(chunks=(b"x" * 20, b"y" * 20))
    middleware = PageCacheMiddleware(app)
    messages = run(middleware, scope(cache))
    assert [message["body"] for message in messages[1:]] == [b"x" * 20, b"y" * 20]
    run(middleware, scope(cache))
    assert len(calls) == 2
    assert cache.lookup(key())[0] is None


def test_invalidation_during_render_prevents_stale_storage():
    cache = PageCache()
    app, _ = responder(after=lambda: cache.invalidate_tenant("alpha"))
    run(PageCacheMiddleware(app), scope(cache))
    assert cache.lookup(key())[0] is None


def test_response_exception_after_final_body_prevents_storage():
    cache = PageCache()

    def fail():
        raise RuntimeError("response failed")

    app, _ = responder(after=fail)
    with pytest.raises(RuntimeError, match="response failed"):
        run(PageCacheMiddleware(app), scope(cache))
    assert cache.lookup(key())[0] is None


def test_incomplete_response_is_not_cached():
    cache = PageCache()

    async def app(request_scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/html")]})
        await send({"type": "http.response.body", "body": b"partial", "more_body": True})

    messages = run(PageCacheMiddleware(app), scope(cache))
    assert messages[1]["body"] == b"partial"
    assert cache.lookup(key())[0] is None


def test_non_http_scope_passes_through_without_cache_access():
    called = []

    async def app(request_scope, receive, send):
        called.append(request_scope)

    run(PageCacheMiddleware(app), {"type": "lifespan"})
    assert called == [{"type": "lifespan"}]


def test_response_trailers_are_forwarded_and_not_cached():
    cache = PageCache()

    async def app(request_scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/html")], "trailers": True})
        await send({"type": "http.response.body", "body": b"page"})
        await send({"type": "http.response.trailers", "headers": [(b"x-checksum", b"123")]})

    messages = run(PageCacheMiddleware(app), scope(cache))
    assert diagnostic(messages) == b"BYPASS"
    assert messages[2] == {"type": "http.response.trailers", "headers": [(b"x-checksum", b"123")]}
    assert cache.lookup(key())[0] is None


def test_dynamic_app_cache_and_exact_raw_key_dimensions():
    cache = PageCache()
    app, calls = responder()
    middleware = PageCacheMiddleware(app)
    request_scope = scope(cache, path="/biography/person", raw_path=b"/biography/%70erson", query=b"a=1&b=2")
    assert diagnostic(run(middleware, request_scope)) == b"MISS"
    assert diagnostic(run(middleware, request_scope)) == b"HIT"
    variants = [
        {"raw_path": b"/biography/person"}, {"query_string": b"b=2&a=1"},
        {"scheme": "https"}, {"headers": [(b"host", b"ALPHA.test:80")]},
        {"state": {"tenant": SimpleNamespace(id="beta")}},
    ]
    for variant in variants:
        assert diagnostic(run(middleware, {**request_scope, **variant})) == b"MISS"
    request_scope["app"].state.page_cache = PageCache()
    assert diagnostic(run(middleware, request_scope)) == b"MISS"
    assert len(calls) == 7
