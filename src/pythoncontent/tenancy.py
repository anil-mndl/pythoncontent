"""Exact domain routing and immutable tenant context for each HTTP request."""

from dataclasses import dataclass, field
import ipaddress
import json
import os
import re
from types import MappingProxyType
from typing import Annotated, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from pythoncontent.site_integrations import DISABLED_INTEGRATIONS
from pythoncontent.page_cache import request_bypasses_cache


def normalize_domain(value: str) -> str:
    """Canonicalize a configured domain, without scheme, path, or port."""
    if not value or value != value.strip():
        raise ValueError("Domains must be nonempty and contain no surrounding whitespace")
    if ":" in value:
        try:
            return str(ipaddress.IPv6Address(value))
        except ValueError as error:
            raise ValueError("Domains must not contain a scheme or port") from error
    try:
        domain = value.removesuffix(".").lower().encode("idna").decode("ascii")
    except UnicodeError as error:
        raise ValueError("Invalid international domain") from error
    if len(domain) > 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in domain.split(".")
    ):
        raise ValueError("Invalid domain name")
    return domain


def domain_from_host(host: str) -> str:
    if not host or host != host.strip():
        raise ValueError("Invalid Host header")
    port = None
    if host.startswith("["):
        close = host.find("]")
        if close == -1:
            raise ValueError("Invalid IPv6 Host header")
        domain = str(ipaddress.IPv6Address(host[1:close]))
        rest = host[close + 1:]
        if rest:
            if not rest.startswith(":"):
                raise ValueError("Invalid Host header")
            port = rest[1:]
    else:
        if host.count(":") > 1:
            raise ValueError("IPv6 Host headers must use brackets")
        domain, separator, value = host.partition(":")
        if separator:
            port = value
        domain = normalize_domain(domain)
    if port is not None and (not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535):
        raise ValueError("Invalid Host port")
    return domain


class Tenant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    id: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
    name: Annotated[str, Field(min_length=1, max_length=100, pattern=r"\S")]
    domains: Annotated[tuple[str, ...], Field(min_length=1)]
    api_key_env: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]*$", max_length=100)]
    database_env_prefix: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]*$", max_length=100)] | None = None
    integrations_env_prefix: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]*$", max_length=100)] | None = None
    theme: Literal["editorial", "modern", "biog", "odssf"] = "editorial"

    @property
    def integrations_prefix(self) -> str:
        return self.integrations_env_prefix or self.database_env_prefix or self.id.upper().replace('-', '_')

    @model_validator(mode="before")
    @classmethod
    def key_variable(cls, data):
        if isinstance(data, dict) and "api_key_env" not in data and isinstance(data.get("id"), str):
            tenant_id = data["id"]
            key_env = "API_KEY" if tenant_id == "default" else "API_KEY_" + tenant_id.upper().replace("-", "_")
            return {**data, "api_key_env": key_env}
        return data

    @field_validator("domains")
    @classmethod
    def valid_domains(cls, domains):
        normalized = tuple(normalize_domain(domain) for domain in domains)
        if len(set(normalized)) != len(normalized):
            raise ValueError("Tenant domain aliases must be unique")
        return normalized


@dataclass(frozen=True)
class TenantRegistry:
    tenants: tuple[Tenant, ...]
    _domains: Mapping[str, Tenant] = field(init=False, repr=False)

    def __post_init__(self):
        if not self.tenants:
            raise ValueError("Configure at least one tenant")
        domains, ids, keys, prefixes, integration_prefixes = {}, set(), set(), set(), set()
        for tenant in self.tenants:
            if tenant.id in ids or tenant.api_key_env in keys:
                raise ValueError("Tenant IDs and API-key environment variables must be unique")
            ids.add(tenant.id)
            keys.add(tenant.api_key_env)
            if tenant.integrations_prefix in integration_prefixes:
                raise ValueError('Site integration environment prefixes must be unique')
            integration_prefixes.add(tenant.integrations_prefix)
            if tenant.database_env_prefix is not None:
                if tenant.database_env_prefix in prefixes:
                    raise ValueError("Site database environment prefixes must be unique")
                prefixes.add(tenant.database_env_prefix)
            for domain in tenant.domains:
                if domain in domains:
                    raise ValueError("A domain can belong to only one tenant")
                domains[domain] = tenant
        object.__setattr__(self, "_domains", MappingProxyType(domains))

    @classmethod
    def from_json(cls, value: str):
        configuration = json.loads(value)
        if not isinstance(configuration, list):
            raise ValueError("TENANTS must be a JSON array")
        return cls(tuple(Tenant.model_validate(item) for item in configuration))

    @classmethod
    def from_environment(cls):
        value = os.environ.get("TENANTS", "").strip()
        if value:
            return cls.from_json(value)
        return cls((Tenant(
            id="default", name="pythoncontent", domains=("localhost", "127.0.0.1", "::1", "testserver"),
            api_key_env="API_KEY",
        ),))

    def resolve(self, host: str) -> Tenant | None:
        return self._domains.get(domain_from_host(host))


class TenantMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        hosts = [value for key, value in scope["headers"] if key.lower() == b"host"]
        try:
            if len(hosts) != 1:
                raise ValueError("Exactly one Host header is required")
            tenant = scope["app"].state.tenants.resolve(hosts[0].decode("ascii"))
        except (ValueError, UnicodeError):
            await JSONResponse({"detail": "Invalid Host header"}, status_code=400)(scope, receive, send)
            return
        if tenant is None:
            await JSONResponse({"detail": "Domain not configured"}, status_code=404)(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        state["tenant"] = tenant
        integrations = getattr(scope['app'].state, 'site_integrations', {})
        state['site_integrations'] = integrations.get(tenant.id, DISABLED_INTEGRATIONS)
        registry = getattr(scope["app"].state, "site_runtimes", None)
        if registry is not None:
            runtime = registry.get(tenant.id)
            path = scope.get('path', '').rstrip('/')
            policy_headers = scope.get('headers', ())
            if not (path == '/api' or path.startswith('/api/')):
                # Public reading pages never personalize catalog data by cookie.
                # A browser reload or an old Laravel session may bypass rendered
                # HTML, but must not rebuild the entire relational catalog.
                # Keep explicit API credentials on the fresh-read path.
                policy_headers = [(key, value) for key, value in policy_headers
                                  if key.lower() not in {b'cookie', b'cache-control', b'pragma'}]
            # API operations query current relational rows. They never build or
            # populate the shared website catalog, including search/list GETs.
            public_read = scope.get('method') == 'GET' and path != '/health' and not (path == '/api' or path.startswith('/api/')) and not request_bypasses_cache(policy_headers, state['site_integrations'])
            view_name = 'for_public_request' if public_read else 'for_request'
            request_view = getattr(runtime.database, view_name, None)
            if request_view is None:
                request_view = getattr(runtime.database, 'for_request', None)
            state["database"] = request_view() if request_view is not None else runtime.database
            state["agent_keys"] = runtime.agent_keys
            state["theme"] = runtime.theme
        else:
            # Compatibility for the legacy in-memory application/test fixture.
            repository = scope["app"].state.database.for_tenant(tenant.id)
            path = scope.get('path', '').rstrip('/')
            policy_headers = [(key, value) for key, value in scope.get('headers', ())
                              if key.lower() not in {b'cookie', b'cache-control', b'pragma'}]
            if (scope.get('method') == 'GET' and not (path == '/api' or path.startswith('/api/')) and path != '/health'
                    and not request_bypasses_cache(policy_headers, state['site_integrations'])):
                public_view = getattr(repository, 'for_public_request', None)
                if public_view is not None:
                    repository = public_view()
            state["database"] = repository
            state["agent_keys"] = getattr(scope["app"].state, "agent_keys", None)
            state["theme"] = tenant.theme
        await self.app(scope, receive, send)
