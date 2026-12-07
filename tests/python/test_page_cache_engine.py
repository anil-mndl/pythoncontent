import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import sys
from threading import Barrier
from types import SimpleNamespace

import pytest

from pythoncontent import page_cache as cache_module
from pythoncontent.cache_resources import graph_size
from pythoncontent.page_cache import CachedPage, PageCache, PageCacheMiddleware
from pythoncontent.themes import get_theme
from test_legacy_database import source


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
    response = page(b"123", ((b"h", b"v"),))  # Five payload bytes per entry.
    size = cache_module._entry_size(key(path=b"/one"), response)
    cache = PageCache(max_bytes=2 * size, max_page_bytes=5)
    assert put(cache, key(path=b"/one"), response)
    assert put(cache, key(path=b"/two"), response)
    assert cache.stats()["current_bytes"] == 2 * size
    assert put(cache, key(path=b"/one"), response)
    assert cache.stats()["current_bytes"] == 2 * size
    assert not put(cache, key(path=b"/big"), page(b"1234", ((b"h", b"v"),)))
    assert put(cache, key(path=b"/new"), response)
    assert cache.lookup(key(path=b"/two"))[0] is None
    assert cache.lookup(key(path=b"/one"))[0] == response
    assert cache.lookup(key(path=b"/new"))[0] == response
    current_size = cache_module._entry_size(key(path=b"/one"), response)
    assert not put(PageCache(max_bytes=current_size - 1), key(path=b"/one"), response)


def test_cache_byte_budget_includes_exact_url_and_tenant_bytes():
    response = page(b"123", ((b"h", b"v"),))
    size = cache_module._entry_size(key(), response)
    cache = PageCache(max_bytes=size, max_page_bytes=5)
    assert put(cache, key(), response)
    assert not put(cache, key(query=b"unknown=" + b"x" * size), response)
    assert cache.lookup(key())[0] == response
    assert put(cache, key(tenant="beta"), response)
    assert cache.lookup(key())[0] is None
    assert cache.lookup(key(tenant="beta"))[0] == response


def test_retained_size_accounts_for_key_page_dependencies_and_bookkeeping():
    cache_key = key(tenant="ténant", query=b"page=2")
    response = CachedPage(200, ((b"content-type", b"text/html"),), b"body",
                          frozenset({("biography", "some-person"), ("article", "other-story")}))
    cache = PageCache()
    assert put(cache, cache_key, response)
    # The retained graph includes every Python container, instance dictionary,
    # string and bytes object, even when the actual payload is tiny.
    owned_bytes = graph_size((cache_key, response))
    record = cache._entries[cache_key]
    bookkeeping = (sys.getsizeof(cache._entries) - sys.getsizeof(OrderedDict())
                   + sys.getsizeof(record) + sys.getsizeof(record[1]) + sys.getsizeof(record[2]))
    assert cache._total_bytes >= owned_bytes + bookkeeping
    assert cache._total_bytes == cache_module._entry_size(cache_key, response)


def test_exact_retained_size_limit_accepts_equal_size_and_rejects_one_byte_less():
    cache_key, response = key(), page()
    size = cache_module._entry_size(cache_key, response)
    assert put(PageCache(max_bytes=size), cache_key, response)
    cache = PageCache(max_bytes=size - 1)
    assert not put(cache, cache_key, response)
    assert cache.stats()["current_bytes"] == cache.stats()["entries"] == 0


@pytest.fixture
def churned_cache():
    now = [0.0]
    cache = PageCache(max_bytes=1024**2, ttl_seconds=5, stale_seconds=0,
                      clock=lambda: now[0])
    # Exceed the byte limit repeatedly so the OrderedDict grows/churns its
    # allocation, rather than testing only a pristine one-entry container.
    for index in range(2048):
        cache_key = key(path=b"/biography/person", query=str(index).encode())
        assert cache.store(cache_key, CachedPage(200, (), b"x"), 0)
    assert cache.stats()["entries"] > 100
    return cache, now


def page_filling_budget(cache, cache_key, occupied_bytes=0):
    probe = CachedPage(200, (), b"x")
    body_size = cache.max_bytes - occupied_bytes - cache_module._entry_size(cache_key, probe) + 1
    response = CachedPage(200, (), b"x" * body_size)
    assert cache_module._entry_size(cache_key, response) + occupied_bytes == cache.max_bytes
    return response


@pytest.mark.parametrize("removal", ["tenant", "content", "expire-store", "expire-lookup"])
@pytest.mark.parametrize("keep_survivor", [False, True])
def test_bulk_removal_reclaims_mapping_capacity_before_near_limit_admission(churned_cache, removal, keep_survivor):
    cache, now = churned_cache
    survivor = key(tenant="beta", path=b"/survivor")
    occupied_bytes = 0
    if keep_survivor:
        now[0] = 2
        assert put(cache, survivor, CachedPage(200, (), b"survivor"))
        occupied_bytes = cache._entries[survivor][2]
    if removal == "tenant":
        cache.invalidate_tenant("alpha")
    elif removal == "content":
        document = {"kind": "biography", "slug": "person", "category": "Other"}
        cache.invalidate_content("alpha", document, document)
    else:
        now[0] = 5
        if removal == "expire-lookup":
            for cache_key in tuple(cache._entries):
                if cache_key[0] == "alpha":
                    assert cache.lookup(cache_key)[0] is None
    if removal != "expire-store":
        assert cache.stats()["entries"] == int(keep_survivor)
        if keep_survivor:
            assert graph_size(cache._entries) <= cache.stats()["current_bytes"]
        else:
            assert sys.getsizeof(cache._entries) == sys.getsizeof(OrderedDict())

    huge_key = key(tenant="gamma", path=b"/huge")
    response = page_filling_budget(cache, huge_key, occupied_bytes)
    assert put(cache, huge_key, response)
    assert cache.stats()["current_bytes"] == cache.max_bytes
    assert graph_size(cache._entries) <= cache.stats()["current_bytes"]
    assert cache.stats()["entries"] == 1 + int(keep_survivor)
    if keep_survivor:
        assert cache.lookup(survivor)[0].body == b"survivor"


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("keep_survivor", [False, True])
def test_lru_eviction_and_replacement_reclaim_mapping_capacity(churned_cache, replacement, keep_survivor):
    cache, _ = churned_cache
    huge_key = next(reversed(cache._entries)) if replacement else key(path=b"/huge")
    survivor = key(tenant="beta", path=b"/survivor")
    occupied_bytes = 0
    if keep_survivor:
        assert put(cache, survivor, CachedPage(200, (), b"survivor"))
        occupied_bytes = cache._entries[survivor][2]
    response = page_filling_budget(cache, huge_key, occupied_bytes)
    assert put(cache, huge_key, response)
    assert cache.stats()["current_bytes"] == cache.max_bytes
    assert graph_size(cache._entries) <= cache.stats()["current_bytes"]
    assert cache.stats()["entries"] == 1 + int(keep_survivor)
    if keep_survivor:
        assert cache.lookup(survivor)[0].body == b"survivor"


def test_hot_hits_and_one_removal_do_not_rebuild_a_well_covered_mapping(churned_cache):
    cache, _ = churned_cache
    entries = cache._entries
    hot = next(iter(entries))
    for _ in range(10):
        assert cache.lookup(hot)[0] is not None
        assert cache._entries is entries
    # Target only one page among a large number of live entries. Reclaiming
    # capacity must be occasional, rather than a full copy on every removal.
    document = {"kind": "article", "slug": "target"}
    target = key(path=b"/article/target")
    assert put(cache, target, CachedPage(200, (), b"target"))
    cache.invalidate_content("alpha", document, document)
    assert cache._entries is entries
    assert cache.lookup(hot)[0] is not None


def test_oversized_metadata_rejection_keeps_useful_pages_and_lru_order():
    response = page(b"small")
    cache_key = key(path=b"/one")
    size = cache_module._entry_size(cache_key, response)
    cache = PageCache(max_bytes=2 * size, max_page_bytes=100)
    assert put(cache, cache_key, response)
    assert put(cache, key(path=b"/two"), response)
    oversized = CachedPage(200, (), b"tiny", frozenset({("biography", "x" * (2 * size))}))
    assert not put(cache, key(path=b"/big"), oversized)
    assert cache.stats()["entries"] == 2
    assert cache.stats()["evictions"] == 0
    assert cache.stats()["rejections"] == 1
    assert put(cache, key(path=b"/new"), response)
    assert cache.lookup(cache_key)[0] is None
    assert cache.lookup(key(path=b"/two"))[0] == response


def test_hot_page_survives_repeated_byte_budget_evictions():
    response = page()
    hot = key(query=b"hot")
    cache = PageCache(max_bytes=2 * cache_module._entry_size(hot, response))
    assert put(cache, hot, response)
    for index in range(12):
        assert cache.lookup(hot)[0] == response
        assert put(cache, key(query=f"{index:03}".encode()), response)
    assert cache.lookup(hot)[0] == response
    assert cache.stats()["entries"] == 2
    assert cache.stats()["evictions"] == 11


def test_concurrent_stores_and_stats_preserve_the_retained_byte_budget():
    response = CachedPage(200, ((b"x-small", b"v"),), b"p",
                          frozenset({("biography", "shared-person")}))
    size = cache_module._entry_size(key(query=b"000"), response)
    cache = PageCache(max_bytes=4 * size)
    start = Barrier(8)

    def store_many(worker):
        start.wait()
        for index in range(80):
            cache_key = key(query=f"{worker * 80 + index:03}".encode())
            assert put(cache, cache_key, response)
            snapshot = cache.stats()
            assert 0 <= snapshot["current_bytes"] <= cache.max_bytes
            assert snapshot["entries"] <= 4

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(store_many, range(8)))
    snapshot = cache.stats()
    assert snapshot["entries"] == 4
    assert snapshot["current_bytes"] == sum(cache_module._entry_size(cache_key, entry[0])
                                            for cache_key, entry in cache._entries.items())
    assert snapshot["evictions"] == 636


def test_stats_count_each_lookup_size_rejection_and_capacity_eviction():
    now = [0.0]
    cache = PageCache(ttl_seconds=5, stale_seconds=2, max_entries=1,
                      max_page_bytes=40, clock=lambda: now[0])
    assert cache.stats() == dict(hits=0, misses=0, evictions=0, rejections=0,
                                current_bytes=0, entries=0)
    response = page()
    assert cache.lookup(key())[0] is None
    assert cache.store(key(), response, 0)
    assert cache.lookup(key())[0] == response
    now[0] = 5
    assert cache.lookup(key())[0] is None
    assert cache.lookup(key(), allow_stale=True)[0] == response
    assert not cache.store(key(path=b"/big"), page(b"x" * 41), 0)
    assert cache.store(key(path=b"/new"), response, 0)
    snapshot = cache.stats()
    assert snapshot == dict(hits=2, misses=2, evictions=1, rejections=1,
                            current_bytes=cache_module._entry_size(key(path=b"/new"), response), entries=1)
    # Callers receive a copy; invalidation and natural expiry are not capacity
    # evictions, and generation rejection is not an oversized rejection.
    snapshot["hits"] = 999
    cache.invalidate_tenant("alpha")
    assert not cache.store(key(), response, 0)
    assert cache.stats() == dict(hits=2, misses=2, evictions=1, rejections=1,
                                current_bytes=0, entries=0)
    assert cache.store(key(), response, cache.lookup(key())[1])
    now[0] = 12
    assert cache.lookup(key(), allow_stale=True)[0] is None
    cache.clear()
    assert cache.stats() == dict(hits=2, misses=4, evictions=1, rejections=1,
                                current_bytes=0, entries=0)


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
        monkeypatch.setenv("PAGE_CACHE_" + suffix, value)
    cache = PageCache.from_environment()
    assert cache.ttl_seconds == 1.5
    assert cache.max_entries == 2
    assert cache.max_bytes == 20
    assert cache.max_page_bytes == 10


def test_low_traffic_defaults_retain_pages_for_a_day(monkeypatch):
    for suffix in ('TTL_SECONDS', 'MAX_ENTRIES', 'MAX_BYTES', 'MAX_PAGE_BYTES'):
        monkeypatch.delenv('PAGE_CACHE_' + suffix, raising=False)
    now = [0.0]
    cache = PageCache(clock=lambda: now[0])
    assert put(cache, key())
    now[0] = 23 * 3600
    assert cache.lookup(key())[0] is not None
    now[0] = 24 * 3600
    assert cache.lookup(key())[0] is None
    configured = PageCache.from_environment()
    assert configured.ttl_seconds == 86400
    assert configured.max_entries == cache.max_entries == 2048
    assert configured.max_bytes == cache.max_bytes == 32 * 1024**2


@pytest.mark.parametrize("suffix,value", [
    ("TTL_SECONDS", "nan"), ("TTL_SECONDS", "inf"), ("TTL_SECONDS", "-1"),
    ("MAX_ENTRIES", "0"), ("MAX_BYTES", "2.5"), ("MAX_PAGE_BYTES", "no"),
])
def test_invalid_environment_configuration(monkeypatch, suffix, value):
    monkeypatch.setenv("PAGE_CACHE_" + suffix, value)
    with pytest.raises(ValueError, match="PAGE_CACHE_" + suffix):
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
    return asyncio.run(invoke(middleware, request_scope))


async def invoke(middleware, request_scope):
    messages = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        messages.append(message)

    await middleware(request_scope, receive, send)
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
    assert cache.stats()["rejections"] == 2


@pytest.mark.parametrize("cacheable", [False, True])
def test_oversized_response_headers_count_one_rejection_only_for_eligible_html(cacheable):
    cache = PageCache(max_page_bytes=40)
    content_type = b"text/html" if cacheable else b"application/json"
    app, calls = responder(headers=((b"content-type", content_type), (b"x-large", b"x" * 41)),
                           chunks=(b"one", b"two", b"three"))
    middleware = PageCacheMiddleware(app)
    for _ in range(2):
        messages = run(middleware, scope(cache))
        assert diagnostic(messages) == b"BYPASS"
        assert b"".join(message["body"] for message in messages[1:]) == b"onetwothree"
    assert len(calls) == 2
    assert cache.stats()["rejections"] == (2 if cacheable else 0)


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


def test_concurrent_misses_share_one_complete_render():
    async def scenario():
        cache = PageCache()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def app(request_scope, receive, send):
            calls.append(request_scope)
            entered.set()
            await release.wait()
            await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'text/html')]})
            await send({'type': 'http.response.body', 'body': b'complete page'})

        middleware = PageCacheMiddleware(app)
        async def request():
            messages = []
            async def receive():
                return {'type': 'http.request', 'body': b''}
            async def send(message):
                messages.append(message)
            await middleware(scope(cache), receive, send)
            return messages

        leader = asyncio.create_task(request())
        await entered.wait()
        followers = [asyncio.create_task(request()) for _ in range(8)]
        # Schedule followers while the first render is still in progress.
        await asyncio.sleep(0)
        release.set()
        responses = await asyncio.gather(leader, *followers)
        assert len(calls) == 1
        assert [diagnostic(response) for response in responses] == [b'MISS'] + [b'HIT'] * 8
        assert all(response[-1]['body'] == b'complete page' for response in responses)

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


@pytest.mark.parametrize('cancel_leader', [False, True])
def test_failed_or_cancelled_build_releases_waiters(cancel_leader):
    async def scenario():
        cache = PageCache()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def app(request_scope, receive, send):
            calls.append(request_scope)
            if len(calls) == 1:
                entered.set()
                await release.wait()
                raise RuntimeError('first render failed')
            await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'text/html')]})
            await send({'type': 'http.response.body', 'body': b'rebuilt'})

        middleware = PageCacheMiddleware(app)
        async def request():
            messages = []
            async def receive():
                return {'type': 'http.request', 'body': b''}
            async def send(message):
                messages.append(message)
            await middleware(scope(cache), receive, send)
            return messages

        leader = asyncio.create_task(request())
        await entered.wait()
        follower = asyncio.create_task(request())
        await asyncio.sleep(0)
        if cancel_leader:
            leader.cancel()
        else:
            release.set()
        with pytest.raises(asyncio.CancelledError if cancel_leader else RuntimeError):
            await leader
        assert (await follower)[-1]['body'] == b'rebuilt'
        assert diagnostic(await request()) == b'HIT'
        assert len(calls) == 2

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


def test_invalidation_allows_fresh_build_while_old_render_is_in_progress():
    async def scenario():
        cache = PageCache()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def app(request_scope, receive, send):
            calls.append(request_scope)
            body = b'fresh'
            if len(calls) == 1:
                entered.set()
                await release.wait()
                body = b'old'
            await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'text/html')]})
            await send({'type': 'http.response.body', 'body': body})

        middleware = PageCacheMiddleware(app)
        async def request():
            messages = []
            async def receive():
                return {'type': 'http.request', 'body': b''}
            async def send(message):
                messages.append(message)
            await middleware(scope(cache), receive, send)
            return messages

        old = asyncio.create_task(request())
        await entered.wait()
        cache.invalidate_tenant('alpha')
        assert (await request())[-1]['body'] == b'fresh'
        release.set()
        assert (await old)[-1]['body'] == b'old'
        current = await request()
        assert diagnostic(current) == b'HIT'
        assert current[-1]['body'] == b'fresh'

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


@pytest.mark.parametrize('variant', [
    {'path': '/biography/other'}, {'tenant': 'beta'}, {'query': b'page=2'},
])
def test_other_urls_and_tenants_can_render_while_a_page_is_building(variant):
    async def scenario():
        cache = PageCache()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def app(request_scope, receive, send):
            calls.append(request_scope)
            if len(calls) == 1:
                entered.set()
                await release.wait()
            await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'text/html')]})
            await send({'type': 'http.response.body', 'body': b'page'})

        middleware = PageCacheMiddleware(app)
        async def request(**kwargs):
            async def receive():
                return {'type': 'http.request', 'body': b''}
            async def send(message):
                pass
            await middleware(scope(cache, **kwargs), receive, send)

        first = asyncio.create_task(request())
        await entered.wait()
        await request(**variant)
        assert len(calls) == 2
        release.set()
        await first
        assert not middleware._builds

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


def test_cancelling_a_waiter_leaves_the_shared_build_running():
    async def scenario():
        cache = PageCache()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def app(request_scope, receive, send):
            calls.append(request_scope)
            entered.set()
            await release.wait()
            await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'text/html')]})
            await send({'type': 'http.response.body', 'body': b'page'})

        middleware = PageCacheMiddleware(app)
        async def request():
            messages = []
            async def receive():
                return {'type': 'http.request', 'body': b''}
            async def send(message):
                messages.append(message)
            await middleware(scope(cache), receive, send)
            return messages

        leader = asyncio.create_task(request())
        await entered.wait()
        waiter = asyncio.create_task(request())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        assert diagnostic(await leader) == b'MISS'
        assert diagnostic(await request()) == b'HIT'
        assert len(calls) == 1
        assert not middleware._builds

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


def test_near_expiry_hit_is_served_before_one_background_refresh():
    async def scenario():
        now = [0.0]
        cache = PageCache(ttl_seconds=10, refresh_ahead_seconds=3, stale_seconds=5, clock=lambda: now[0])
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def app(request_scope, receive, send):
            calls.append(request_scope)
            body = b'original'
            if len(calls) > 1:
                started.set()
                await release.wait()
                body = b'refreshed'
            await send({'type':'http.response.start','status':200,'headers':[(b'content-type',b'text/html')]})
            await send({'type':'http.response.body','body':body})
        middleware = PageCacheMiddleware(app)
        request_scope = scope(cache)
        assert diagnostic(await invoke(middleware, request_scope)) == b'MISS'
        now[0] = 7
        hit = await invoke(middleware, request_scope)
        assert diagnostic(hit) == b'HIT' and hit[-1]['body'] == b'original'
        await started.wait()
        # The next visitors also get the old page while the refresh is blocked,
        # including just after its original expiry (within the grace period).
        for moment in (8, 10, 11):
            now[0] = moment
            assert (await invoke(middleware, request_scope))[-1]['body'] == b'original'
        assert len(calls) == 2
        release.set()
        await asyncio.gather(*request_scope['app'].state.page_cache_tasks)
        assert (await invoke(middleware, request_scope))[-1]['body'] == b'refreshed'
        assert len(calls) == 2
        assert not middleware._builds
    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


def test_background_refresh_reuses_the_valid_shared_public_catalog(source, monkeypatch):
    from pythoncontent.legacy_database import LegacyPostgresDatabase
    _, factory, _ = source
    repo = LegacyPostgresDatabase(factory)
    loads, public_views = [], []
    original = LegacyPostgresDatabase._load_snapshot

    def counted(self):
        loads.append(self._public_request)
        return original(self)

    monkeypatch.setattr(LegacyPostgresDatabase, "_load_snapshot", counted)

    async def scenario():
        now = [0.0]
        cache = PageCache(ttl_seconds=10, refresh_ahead_seconds=3, clock=lambda: now[0])

        async def app(request_scope, receive, send):
            database = request_scope["state"]["database"]
            public_views.append(database._public_request)
            body = database.browse(query="Old").items[0]["name"].encode()
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/html")]})
            await send({"type": "http.response.body", "body": body})

        middleware = PageCacheMiddleware(app)
        request_scope = scope(cache)
        request_scope["state"]["database"] = repo.for_public_request()
        assert diagnostic(await invoke(middleware, request_scope)) == b"MISS"
        now[0] = 7
        assert diagnostic(await invoke(middleware, request_scope)) == b"HIT"
        await asyncio.gather(*request_scope["app"].state.page_cache_tasks)
        assert public_views == [True, True]
        assert loads == [True]
        assert not middleware._builds

    try:
        asyncio.run(asyncio.wait_for(scenario(), timeout=2))
    finally:
        repo.close_public_cache()


def test_background_refresh_falls_back_for_repositories_without_public_views():
    async def scenario():
        now = [0.0]
        cache = PageCache(ttl_seconds=10, refresh_ahead_seconds=3, clock=lambda: now[0])
        fresh = SimpleNamespace(label=b"fresh")

        class Repository:
            label = b"original"

            def for_request(self):
                return fresh

        async def app(request_scope, receive, send):
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/html")]})
            await send({"type": "http.response.body", "body": request_scope["state"]["database"].label})

        middleware = PageCacheMiddleware(app)
        request_scope = scope(cache)
        request_scope["state"]["database"] = Repository()
        assert (await invoke(middleware, request_scope))[-1]["body"] == b"original"
        now[0] = 7
        assert (await invoke(middleware, request_scope))[-1]["body"] == b"original"
        await asyncio.gather(*request_scope["app"].state.page_cache_tasks)
        assert (await invoke(middleware, request_scope))[-1]["body"] == b"fresh"

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


@pytest.mark.parametrize('failure', ['exception', 'http-error'])
def test_failed_refresh_keeps_cached_page_without_extending_its_lifetime(failure):
    async def scenario():
        now = [0.0]
        cache = PageCache(ttl_seconds=10, refresh_ahead_seconds=3, stale_seconds=5, clock=lambda: now[0])
        calls = []
        async def app(request_scope, receive, send):
            calls.append(request_scope)
            if len(calls) == 2 and failure == 'exception':
                raise RuntimeError('refresh failed')
            status = 503 if len(calls) == 2 else 200
            await send({'type':'http.response.start','status':status,'headers':[(b'content-type',b'text/html')]})
            await send({'type':'http.response.body','body':b'old' if len(calls)==1 else b'new'})
        middleware = PageCacheMiddleware(app)
        request_scope = scope(cache)
        await invoke(middleware, request_scope)
        now[0] = 7
        assert (await invoke(middleware, request_scope))[-1]['body'] == b'old'
        await asyncio.gather(*request_scope['app'].state.page_cache_tasks)
        now[0] = 11
        assert cache.lookup(key(scheme='http:editorial:' + get_theme('editorial').version), allow_stale=True)[0].body == b'old'
        now[0] = 15
        fresh = await invoke(middleware, request_scope)
        assert diagnostic(fresh) == b'MISS' and fresh[-1]['body'] == b'new'
        assert not middleware._builds
    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


def test_edit_during_background_refresh_cannot_restore_invalidated_page():
    async def scenario():
        from pythoncontent.mock_data import sample_documents
        document = next(document for document in sample_documents().values() if document['slug'] == 'elon-musk')
        now = [0.0]
        cache = PageCache(ttl_seconds=10, refresh_ahead_seconds=3, clock=lambda: now[0])
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def app(request_scope, receive, send):
            calls.append(request_scope)
            if len(calls) == 2:
                started.set()
                await release.wait()
            await send({'type':'http.response.start','status':200,'headers':[(b'content-type',b'text/html')]})
            await send({'type':'http.response.body','body':str(len(calls)).encode()})
        middleware = PageCacheMiddleware(app)
        request_scope = scope(cache, path='/biography/elon-musk')
        await invoke(middleware, request_scope)
        now[0] = 7
        await invoke(middleware, request_scope)
        await started.wait()
        cache.invalidate_content('alpha', document, document)
        fresh = await invoke(middleware, request_scope)
        assert diagnostic(fresh) == b'MISS' and fresh[-1]['body'] == b'3'
        release.set()
        await asyncio.gather(*request_scope['app'].state.page_cache_tasks)
        current = await invoke(middleware, request_scope)
        assert diagnostic(current) == b'HIT' and current[-1]['body'] == b'3'
        assert len(calls) == 3
    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


@pytest.mark.parametrize('field', ['refresh_ahead_seconds', 'stale_seconds'])
@pytest.mark.parametrize('value', [-1, float('nan'), float('inf'), True])
def test_invalid_refresh_settings_fail(field, value):
    with pytest.raises(ValueError, match=field):
        PageCache(**{field:value})


@pytest.mark.parametrize('suffix', ['REFRESH_AHEAD_SECONDS', 'STALE_SECONDS'])
def test_refresh_configuration_is_validated(monkeypatch, suffix):
    monkeypatch.setenv('PAGE_CACHE_' + suffix, 'invalid')
    with pytest.raises(ValueError, match='PAGE_CACHE_' + suffix):
        PageCache.from_environment()


def test_cancelled_refresh_waits_for_sync_database_work_to_finish():
    from threading import Event
    from starlette.concurrency import run_in_threadpool
    async def scenario():
        now = [0.0]
        cache = PageCache(ttl_seconds=10, refresh_ahead_seconds=3, clock=lambda: now[0])
        started, release, worker_finished = Event(), Event(), Event()
        calls = []
        def database_work():
            started.set()
            release.wait(timeout=2)
            worker_finished.set()
        async def app(request_scope, receive, send):
            calls.append(request_scope)
            if len(calls) > 1:
                await run_in_threadpool(database_work)
            await send({'type':'http.response.start','status':200,'headers':[(b'content-type',b'text/html')]})
            await send({'type':'http.response.body','body':b'page'})
        middleware = PageCacheMiddleware(app)
        request_scope = scope(cache)
        await invoke(middleware, request_scope)
        now[0] = 7
        await invoke(middleware, request_scope)
        while not started.is_set():
            await asyncio.sleep(0)
        task = next(iter(request_scope['app'].state.page_cache_tasks))
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert worker_finished.is_set()
        assert not middleware._builds
    asyncio.run(asyncio.wait_for(scenario(), timeout=3))
