"""Bounded process-local HTML cache and anonymous public-page ASGI middleware."""

from collections import OrderedDict
from dataclasses import dataclass
import asyncio
import math
import logging
import os
import re
import sys
from threading import RLock
import time
from typing import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from pythoncontent.cache_resources import graph_size
from pythoncontent.themes import get_theme
from pythoncontent.page_dependencies import affected_page
from pythoncontent.site_integrations import DISABLED_INTEGRATIONS


CacheKey = tuple[str, str, bytes, bytes, bytes]
DEFAULT_TTL_SECONDS = 86400
DEFAULT_MAX_ENTRIES = 2048
DEFAULT_MAX_BYTES = 32 * 1024**2
# Conservatively cover the OrderedDict node/hash-table allocation, stored
# (page, expiry, size) tuple, float deadline and integer size for each entry.
# This exceeds their combined one-entry allocation on supported CPython.
_ENTRY_OVERHEAD = 512
# Leave 128 bytes per entry for its record/deadline/size objects. A mapping
# that retains more than its remaining reserve must release its old capacity.
_ENTRY_MAPPING_ALLOWANCE = _ENTRY_OVERHEAD - 128
logger = logging.getLogger(__name__)


def _key_size(key: CacheKey) -> int:
    return graph_size(key)


@dataclass(frozen=True)
class CachedPage:
    status: int
    headers: tuple[tuple[bytes, bytes], ...]
    body: bytes
    dependencies: frozenset[tuple[str, str]] = frozenset()

    def __post_init__(self):
        # Own immutable copies even if a caller supplied mutable byte buffers.
        object.__setattr__(self, "headers", tuple((bytes(name), bytes(value)) for name, value in self.headers))
        object.__setattr__(self, "body", bytes(self.body))
        object.__setattr__(self, "dependencies", frozenset(self.dependencies))


def _entry_size(key: CacheKey, page: CachedPage) -> int:
    """Charge owned key/page graphs plus conservative per-entry bookkeeping.

    Immutable objects shared by multiple entries are charged to every entry.
    The payload-only max_page_bytes limit remains independent of this retained
    size, which includes Python headers, containers and dependency metadata.
    """
    return _key_size(key) + graph_size(page) + _ENTRY_OVERHEAD


class PageCache:
    def __init__(
        self, ttl_seconds: float = DEFAULT_TTL_SECONDS, max_entries: int = DEFAULT_MAX_ENTRIES,
        max_bytes: int = DEFAULT_MAX_BYTES, max_page_bytes: int = 2 * 1024**2,
        clock: Callable[[], float] = time.monotonic,
        refresh_ahead_seconds: float | None = None, stale_seconds: float = 300,
    ):
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)) or not math.isfinite(ttl_seconds) or ttl_seconds < 0:
            raise ValueError("ttl_seconds must be finite and nonnegative")
        for name, value in (("max_entries", max_entries), ("max_bytes", max_bytes), ("max_page_bytes", max_page_bytes)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.ttl_seconds = ttl_seconds
        if refresh_ahead_seconds is None:
            refresh_ahead_seconds = min(3600, ttl_seconds * 0.1)
        for name, value in (("refresh_ahead_seconds", refresh_ahead_seconds), ("stale_seconds", stale_seconds)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and nonnegative")
        self.refresh_ahead_seconds = min(refresh_ahead_seconds, ttl_seconds)
        self.stale_seconds = stale_seconds
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.max_page_bytes = max_page_bytes
        self._clock = clock
        self._lock = RLock()
        self._entries: OrderedDict[CacheKey, tuple[CachedPage, float, int]] = OrderedDict()
        self._total_bytes = 0
        self._counters = dict(hits=0, misses=0, evictions=0, rejections=0)
        self._generations: dict[str, int] = {}
        self._sequence = 0
        self._epoch = 0

    @classmethod
    def from_environment(cls, environ=None):
        env = os.environ if environ is None else environ
        values = {}
        for field, suffix, default, converter in (
            ("ttl_seconds", "TTL_SECONDS", str(DEFAULT_TTL_SECONDS), float),
            ("max_entries", "MAX_ENTRIES", str(DEFAULT_MAX_ENTRIES), int),
            ("max_bytes", "MAX_BYTES", str(DEFAULT_MAX_BYTES), int),
            ("max_page_bytes", "MAX_PAGE_BYTES", str(2 * 1024**2), int),
        ):
            variable = "PAGE_CACHE_" + suffix
            try:
                value = converter(env.get(variable, default))
                if field == "ttl_seconds":
                    valid = math.isfinite(value) and value >= 0
                else:
                    valid = value > 0
                if not valid:
                    raise ValueError("out of range")
            except (ValueError, OverflowError) as error:
                raise ValueError(f"Invalid {variable}") from error
            values[field] = value
        for field, suffix in (("refresh_ahead_seconds", "REFRESH_AHEAD_SECONDS"), ("stale_seconds", "STALE_SECONDS")):
            variable = "PAGE_CACHE_" + suffix
            if variable in env:
                try:
                    value = float(env[variable])
                    if not math.isfinite(value) or value < 0:
                        raise ValueError("out of range")
                except (ValueError, OverflowError) as error:
                    raise ValueError(f"Invalid {variable}") from error
                values[field] = value
        return cls(**values)

    @property
    def enabled(self) -> bool:
        return self.ttl_seconds > 0

    def _compact_entries(self):
        # OrderedDict.pop() releases nodes but keeps its high-water hash table.
        # Check the allocation in O(1); rebuild only after enough removals (or
        # churn) exhaust its per-entry reserve, preserving the current LRU order.
        if not self._entries:
            self._entries.clear()
        elif sys.getsizeof(self._entries) > len(self._entries) * _ENTRY_MAPPING_ALLOWANCE:
            self._entries = OrderedDict(self._entries)

    def _remove(self, key: CacheKey, *, eviction: bool = False):
        self._total_bytes -= self._entries.pop(key)[2]
        if eviction:
            self._counters["evictions"] += 1
        self._compact_entries()

    def _expire(self, now: float):
        for key, (_, expires_at, _) in tuple(self._entries.items()):
            if expires_at + self.stale_seconds <= now:
                self._remove(key)

    def lookup(self, key: CacheKey, *, allow_stale: bool = False) -> tuple[CachedPage | None, int]:
        with self._lock:
            generation = self._generations.get(key[0], self._epoch)
            entry = self._entries.get(key)
            if entry is None:
                self._counters["misses"] += 1
                return None, generation
            now = self._clock()
            if not self.enabled or entry[1] + self.stale_seconds <= now:
                self._remove(key)
                self._counters["misses"] += 1
                return None, generation
            if not allow_stale and entry[1] <= now:
                self._counters["misses"] += 1
                return None, generation
            self._entries.move_to_end(key)
            self._counters["hits"] += 1
            return entry[0], generation

    def needs_refresh(self, key: CacheKey) -> bool:
        with self._lock:
            entry = self._entries.get(key)
            return entry is not None and self._clock() >= entry[1] - self.refresh_ahead_seconds

    def _reject_oversized(self):
        # Streaming capture can hit its limit without constructing a CachedPage.
        with self._lock:
            self._counters["rejections"] += 1

    def store(self, key: CacheKey, page: CachedPage, generation: int) -> bool:
        payload_size = len(page.body) + sum(len(name) + len(value) for name, value in page.headers)
        size = _entry_size(key, page)
        with self._lock:
            if not self.enabled or generation != self._generations.get(key[0], self._epoch):
                return False
            if payload_size > self.max_page_bytes or size > self.max_bytes:
                self._reject_oversized()
                return False
            now = self._clock()
            self._expire(now)
            if key in self._entries:
                self._remove(key)
            while self._entries and (len(self._entries) >= self.max_entries or self._total_bytes + size > self.max_bytes):
                victim = next((candidate for candidate, (_, expires_at, _) in self._entries.items()
                               if expires_at <= now), next(iter(self._entries)))
                self._remove(victim, eviction=True)
            self._entries[key] = page, now + self.ttl_seconds, size
            self._total_bytes += size
            self._compact_entries()
            return True

    def stats(self) -> dict[str, int]:
        """Return a locked snapshot of lifetime counters and retained usage.

        Each lookup counts once, including coalesced-request retries. Returning
        an allowed stale page is a hit; refusing stale data is a miss. Evictions
        count capacity removals, excluding expiry and explicit invalidation.
        Rejections count oversized HTML capture/admission attempts, excluding
        disabled/generation guards.
        """
        with self._lock:
            return dict(self._counters, current_bytes=self._total_bytes, entries=len(self._entries))

    def invalidate_content(self, tenant_id: str, before: dict | None, after: dict | None):
        with self._lock:
            # Reject pre-edit in-flight renders without discarding unrelated
            # cached pages. The tenant generation is a race guard, not a purge.
            self._sequence += 1
            self._generations[tenant_id] = self._sequence
            for key, (page, _, _) in tuple(self._entries.items()):
                if key[0] == tenant_id and affected_page(key, page.dependencies, before, after):
                    self._remove(key)

    def invalidate_tenant(self, tenant_id: str):
        with self._lock:
            self._sequence += 1
            self._generations[tenant_id] = self._sequence
            for key in tuple(self._entries):
                if key[0] == tenant_id:
                    self._remove(key)

    def clear(self):
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0
            self._sequence += 1
            self._epoch = self._sequence
            self._generations.clear()


_PUBLIC_PATHS = frozenset({
    "/", "/biography", "/articles", "/categories", "/search", "/tags", "/about", "/contact",
    "/static/terms-of-use", "/static/privacy-policy",
    "/static/coronavirus",
})
_PUBLIC_PREFIXES = ("/biography/", "/article/", "/product/", "/category/", "/tag/", "/bio/", "/video/")
# Cloudflare sets these at the hosting edge; application handlers never use
# them to authenticate or personalize pages. Themes with provider scripts also
# allow their known client-only cookies; application cookies still bypass.
_EDGE_COOKIES = frozenset({b"__cf_bm", b"cf_clearance"})


def _directives(headers, header_name: bytes):
    for name, value in headers:
        if name.lower() == header_name:
            for part in value.lower().split(b","):
                directive, separator, argument = part.strip().partition(b"=")
                yield directive.strip(), argument.strip().strip(b'"') if separator else b""


def request_bypasses_cache(headers, integrations=DISABLED_INTEGRATIONS) -> bool:
    if any(name.lower() in {b"authorization", b"x-api-key"} for name, _ in headers):
        return True
    for name, value in headers:
        if name.lower() != b"cookie":
            continue
        for cookie in value.split(b";"):
            cookie_name, separator, cookie_value = cookie.strip().partition(b"=")
            public_cookie = (
                cookie_name in _EDGE_COOKIES
                or (integrations.analytics and
                    (cookie_name in {b'_ga', b'_gid', b'_gat'}
                     or re.fullmatch(rb'_ga_[A-Za-z0-9]+', cookie_name) is not None))
                or (integrations.ads and cookie_name in {b'__gads', b'__gpi', b'__eoi', b'__gpi_opt_out'})
            )
            if (not separator or not public_cookie
                    or any(byte <= 32 or byte >= 127 or byte in b'",;\\' for byte in cookie_value)):
                return True
    if any(name in {b"no-cache", b"no-store"} or (name == b"max-age" and value == b"0") for name, value in _directives(headers, b"cache-control")):
        return True
    return any(name == b"no-cache" for name, _ in _directives(headers, b"pragma"))


def _response_cacheable(message: Message) -> bool:
    headers = message.get("headers", ())
    if message["status"] != 200 or message.get("trailers", False):
        return False
    content_types = [value.split(b";", 1)[0].strip().lower() for name, value in headers if name.lower() == b"content-type"]
    if content_types != [b"text/html"]:
        return False
    if any(name.lower() in {b"set-cookie", b"vary"} for name, _ in headers):
        return False
    return not any(name in {b"private", b"no-cache", b"no-store"} for name, _ in _directives(headers, b"cache-control"))


def _diagnostic_headers(headers, value: bytes) -> list[tuple[bytes, bytes]]:
    return [(name, content) for name, content in headers if name.lower() != b"x-page-cache"] + [(b"x-page-cache", value)]


class PageCacheMiddleware:
    """Run inside TenantMiddleware, before handlers render anonymous public HTML."""

    def __init__(self, app: ASGIApp):
        self.app = app
        # Events live only for active renders. Include the loop so separate
        # TestClient/server loops never wait on another loop's event.
        self._builds: dict[tuple[asyncio.AbstractEventLoop, PageCache, CacheKey, int], asyncio.Event] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path not in _PUBLIC_PATHS and not path.startswith(_PUBLIC_PREFIXES):
            await self.app(scope, receive, send)
            return

        cache = getattr(scope["app"].state, "page_cache", None)
        tenant = scope.get("state", {}).get("tenant")
        headers = scope.get("headers", ())
        hosts = [value for name, value in headers if name.lower() == b"host"]
        bypass = (
            cache is None or not cache.enabled or tenant is None or len(hosts) != 1
            or scope.get("method") != "GET" or request_bypasses_cache(
                headers, scope.get('state', {}).get('site_integrations', DISABLED_INTEGRATIONS))
        )
        if bypass:
            async def bypass_send(message: Message):
                if message["type"] == "http.response.start":
                    message = {**message, "headers": _diagnostic_headers(message.get("headers", ()), b"BYPASS")}
                await send(message)

            await self.app(scope, receive, bypass_send)
            return

        theme_id = scope.get("state", {}).get("theme", getattr(tenant, "theme", "editorial"))
        theme = get_theme(theme_id)
        key: CacheKey = (
            tenant.id, scope.get("scheme", "http") + ':' + theme.id + ':' + theme.version, hosts[0],
            scope.get("raw_path", path.encode("utf-8")), scope.get("query_string", b""),
        )
        while True:
            cached, generation = cache.lookup(key, allow_stale=True)
            if cached is not None:
                await send({"type": "http.response.start", "status": cached.status, "headers": _diagnostic_headers(cached.headers, b"HIT")})
                await send({"type": "http.response.body", "body": cached.body, "more_body": False})
                if cache.needs_refresh(key):
                    self._refresh(scope, cache, key, generation)
                return

            # One render per page and tenant generation. An API edit can start
            # a fresh build immediately, without waiting for an older render.
            build_key = (asyncio.get_running_loop(), cache, key, generation)
            building = self._builds.get(build_key)
            if building is not None:
                await building.wait()
                continue
            building = asyncio.Event()
            self._builds[build_key] = building
            try:
                await self._render(scope, receive, send, cache, key, generation)
            finally:
                # Wake waiters even on exceptions, disconnects, or cancellation.
                # They recheck the cache and retry if nothing was stored.
                del self._builds[build_key]
                building.set()
            return

    def _refresh(self, scope: Scope, cache: PageCache, key: CacheKey, generation: int):
        state = scope['app'].state
        tasks = getattr(state, 'page_cache_tasks', None)
        if tasks is None:
            tasks = state.page_cache_tasks = set()
        build_key = (asyncio.get_running_loop(), cache, key, generation)
        # Keep background database work bounded on the small hosting instance.
        if tasks or build_key in self._builds:
            return
        building = asyncio.Event()
        self._builds[build_key] = building
        refresh_scope = {**scope, 'state': dict(scope.get('state', {}))}
        refresh_scope['state'].pop('page_dependencies', None)

        async def refresh():
            async def receive():
                return {'type': 'http.request', 'body': b'', 'more_body': False}
            async def discard(message):
                pass
            try:
                # Start a new request view while reusing the shared public
                # catalog instead of selecting the fresh editing/API view.
                database = refresh_scope['state'].get('database')
                for_request = getattr(database, 'for_public_request', None)
                if for_request is None:
                    for_request = getattr(database, 'for_request', None)
                if for_request is not None:
                    refresh_scope['state']['database'] = for_request()
                render = asyncio.create_task(self._render(refresh_scope, receive, discard, cache, key, generation))
                try:
                    await asyncio.shield(render)
                except asyncio.CancelledError:
                    # Cancelling an asyncio wrapper does not stop a sync handler
                    # already running in Starlette's worker pool. Drain it before
                    # shutdown disposes its database engine.
                    await asyncio.gather(render, return_exceptions=True)
                    raise
            except Exception as error:
                logger.warning('Page cache refresh failed (%s)', type(error).__name__)
            finally:
                self._builds.pop(build_key, None)
                building.set()

        task = asyncio.create_task(refresh(), name='page-cache-refresh')
        tasks.add(task)
        def finished(task):
            tasks.discard(task)
            # Cancellation before the coroutine first runs skips its finally.
            self._builds.pop(build_key, None)
            building.set()
        task.add_done_callback(finished)

    async def _render(self, scope: Scope, receive: Receive, send: Send,
                      cache: PageCache, key: CacheKey, generation: int):
        response_headers = ()
        response_status = 0
        captured: list[bytes] = []
        captured_size = 0
        capture = False
        complete = False
        capture_limit = min(cache.max_page_bytes, cache.max_bytes - _key_size(key))

        async def capture_send(message: Message):
            nonlocal response_headers, response_status, captured_size, capture, complete
            if message["type"] == "http.response.start":
                response_headers = tuple((bytes(name), bytes(value)) for name, value in message.get("headers", ()) if name.lower() != b"x-page-cache")
                response_status = message["status"]
                captured_size = sum(len(name) + len(value) for name, value in response_headers)
                cacheable = _response_cacheable(message)
                capture = cacheable and captured_size <= capture_limit
                if cacheable and not capture:
                    cache._reject_oversized()
                message = {**message, "headers": _diagnostic_headers(message.get("headers", ()), b"MISS" if capture else b"BYPASS")}
            elif message["type"] == "http.response.body":
                if capture:
                    body = message.get("body", b"")
                    captured_size += len(body)
                    if captured_size <= capture_limit:
                        captured.append(bytes(body))
                    else:
                        captured.clear()
                        capture = False
                        cache._reject_oversized()
                if not message.get("more_body", False):
                    complete = True
            await send(message)

        # Store only after the entire application returns successfully. A render
        # invalidated during execution cannot refill the cache with an old page.
        await self.app(scope, receive, capture_send)
        if capture and complete:
            dependencies = scope.get('state', {}).get('page_dependencies', frozenset())
            cache.store(key, CachedPage(response_status, response_headers, b"".join(captured), dependencies), generation)
