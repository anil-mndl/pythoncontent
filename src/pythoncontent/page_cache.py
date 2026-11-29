"""Bounded process-local HTML cache and anonymous public-page ASGI middleware."""

from collections import OrderedDict
from dataclasses import dataclass
import math
import os
from threading import RLock
import time
from typing import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from pythoncontent.themes import get_theme


CacheKey = tuple[str, str, bytes, bytes, bytes]


def _key_size(key: CacheKey) -> int:
    return len(key[0].encode("utf-8")) + len(key[1].encode("utf-8")) + sum(len(part) for part in key[2:])


@dataclass(frozen=True)
class CachedPage:
    status: int
    headers: tuple[tuple[bytes, bytes], ...]
    body: bytes

    def __post_init__(self):
        # Own immutable copies even if a caller supplied mutable byte buffers.
        object.__setattr__(self, "headers", tuple((bytes(name), bytes(value)) for name, value in self.headers))
        object.__setattr__(self, "body", bytes(self.body))


class PageCache:
    def __init__(
        self, ttl_seconds: float = 300, max_entries: int = 512,
        max_bytes: int = 64 * 1024**2, max_page_bytes: int = 2 * 1024**2,
        clock: Callable[[], float] = time.monotonic,
    ):
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)) or not math.isfinite(ttl_seconds) or ttl_seconds < 0:
            raise ValueError("ttl_seconds must be finite and nonnegative")
        for name, value in (("max_entries", max_entries), ("max_bytes", max_bytes), ("max_page_bytes", max_page_bytes)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.max_page_bytes = max_page_bytes
        self._clock = clock
        self._lock = RLock()
        self._entries: OrderedDict[CacheKey, tuple[CachedPage, float, int]] = OrderedDict()
        self._total_bytes = 0
        self._generations: dict[str, int] = {}
        self._sequence = 0
        self._epoch = 0

    @classmethod
    def from_environment(cls):
        values = {}
        for field, suffix, default, converter in (
            ("ttl_seconds", "TTL_SECONDS", "300", float),
            ("max_entries", "MAX_ENTRIES", "512", int),
            ("max_bytes", "MAX_BYTES", str(64 * 1024**2), int),
            ("max_page_bytes", "MAX_PAGE_BYTES", str(2 * 1024**2), int),
        ):
            variable = "PAGE_CACHE_" + suffix
            try:
                value = converter(os.environ.get(variable, default))
                if field == "ttl_seconds":
                    valid = math.isfinite(value) and value >= 0
                else:
                    valid = value > 0
                if not valid:
                    raise ValueError("out of range")
            except (ValueError, OverflowError) as error:
                raise ValueError(f"Invalid {variable}") from error
            values[field] = value
        return cls(**values)

    @property
    def enabled(self) -> bool:
        return self.ttl_seconds > 0

    def _remove(self, key: CacheKey):
        self._total_bytes -= self._entries.pop(key)[2]

    def _expire(self, now: float):
        for key, (_, expires_at, _) in tuple(self._entries.items()):
            if expires_at <= now:
                self._remove(key)

    def lookup(self, key: CacheKey) -> tuple[CachedPage | None, int]:
        with self._lock:
            generation = self._generations.get(key[0], self._epoch)
            entry = self._entries.get(key)
            if entry is None:
                return None, generation
            if not self.enabled or entry[1] <= self._clock():
                self._remove(key)
                return None, generation
            self._entries.move_to_end(key)
            return entry[0], generation

    def store(self, key: CacheKey, page: CachedPage, generation: int) -> bool:
        payload_size = len(page.body) + sum(len(name) + len(value) for name, value in page.headers)
        size = payload_size + _key_size(key)
        with self._lock:
            if not self.enabled or generation != self._generations.get(key[0], self._epoch):
                return False
            now = self._clock()
            self._expire(now)
            if payload_size > self.max_page_bytes or size > self.max_bytes:
                return False
            if key in self._entries:
                self._remove(key)
            while self._entries and (len(self._entries) >= self.max_entries or self._total_bytes + size > self.max_bytes):
                self._remove(next(iter(self._entries)))
            self._entries[key] = page, now + self.ttl_seconds, size
            self._total_bytes += size
            return True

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
    "/", "/biography", "/categories", "/search", "/tags", "/about", "/contact",
    "/static/terms-of-use", "/static/privacy-policy",
    "/static/coronavirus",
})
_PUBLIC_PREFIXES = ("/biography/", "/article/", "/product/", "/category/", "/tag/", "/bio/", "/video/")


def _directives(headers, header_name: bytes):
    for name, value in headers:
        if name.lower() == header_name:
            for part in value.lower().split(b","):
                directive, separator, argument = part.strip().partition(b"=")
                yield directive.strip(), argument.strip().strip(b'"') if separator else b""


def _request_bypasses(headers) -> bool:
    if any(name.lower() in {b"cookie", b"authorization", b"x-api-key"} for name, _ in headers):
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
            or scope.get("method") != "GET" or _request_bypasses(headers)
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
        cached, generation = cache.lookup(key)
        if cached is not None:
            await send({"type": "http.response.start", "status": cached.status, "headers": _diagnostic_headers(cached.headers, b"HIT")})
            await send({"type": "http.response.body", "body": cached.body, "more_body": False})
            return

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
                capture = _response_cacheable(message) and captured_size <= capture_limit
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
                if not message.get("more_body", False):
                    complete = True
            await send(message)

        # Store only after the entire application returns successfully. A render
        # invalidated during execution cannot refill the cache with an old page.
        await self.app(scope, receive, capture_send)
        if capture and complete:
            cache.store(key, CachedPage(response_status, response_headers, b"".join(captured)), generation)
