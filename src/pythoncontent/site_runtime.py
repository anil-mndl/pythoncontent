"""Immutable, startup-owned database and credential services for exact-host sites."""

from collections.abc import Mapping
from dataclasses import dataclass, field
import os
import logging
from types import MappingProxyType

from sqlalchemy import Engine
from sqlalchemy.engine import URL

from pythoncontent.cache_resources import CacheResources, CacheSettings
from pythoncontent.agent_keys import AgentKeyStore, InMemoryAgentKeyStore, PostgresAgentKeyStore
from pythoncontent.database import ContentRepository, MockDatabase
from pythoncontent.legacy_schema import validate_table_prefix
from pythoncontent.mock_data import sample_documents, sample_type_documents
from pythoncontent.runtime import create_runtime, get_database_url
from pythoncontent.tenancy import Tenant, TenantRegistry

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SiteRuntime:
    tenant: Tenant
    database: ContentRepository = field(repr=False)
    agent_keys: AgentKeyStore = field(repr=False)
    engine: Engine | None = field(default=None, repr=False)

    @property
    def theme(self) -> str:
        return self.tenant.theme


def _site_environment(tenant: Tenant, env: Mapping[str, str], legacy: bool) -> dict[str, str]:
    """Copy only this site's credentials into the existing lazy runtime contract."""
    if tenant.database_env_prefix is None:
        if not legacy:
            raise ValueError('Every PostgreSQL site requires a database environment prefix')
        return dict(env)
    prefix = tenant.database_env_prefix
    result = {'DATABASE_BACKEND': 'postgres',
              'DB_TABLE_PREFIX': env.get(f'{prefix}_DB_TABLE_PREFIX', '')}
    result.update({key:value for key, value in env.items() if key.startswith('CONTENT_CACHE_')})
    url_key = f'{prefix}_DATABASE_URL'
    fields = {'HOST': 'HOST', 'PORT': 'PORT', 'NAME': 'DB', 'USER': 'USER',
              'PASSWORD': 'PASSWORD', 'SSLMODE': 'SSLMODE'}
    component_keys = [f'{prefix}_DB_{suffix}' for suffix in fields]
    if url_key in env and any(key in env for key in component_keys):
        raise ValueError('Configure either a site database URL or database components')
    if url_key in env:
        result['DATABASE_URL'] = env[url_key]
    else:
        for suffix, target in fields.items():
            key = f'{prefix}_DB_{suffix}'
            if key in env:
                result[f'PGSQL_{target}'] = env[key]
    return result


def _site_url(tenant: Tenant, env: Mapping[str, str], legacy: bool) -> tuple[dict[str, str], URL]:
    mapped = _site_environment(tenant, env, legacy)
    validate_table_prefix(mapped.get('DB_TABLE_PREFIX', ''))
    url = get_database_url(mapped)
    if not legacy and set(url.query) - {'sslmode'}:
        # libpq query arguments can override the host, role, or database in the
        # URL authority/path. Only the documented SSL-mode query is supported.
        raise ValueError('Site database URLs support only the sslmode query parameter')
    if not legacy and (not url.username or not url.username.strip()
                       or not url.password or not url.password.strip()
                       or not url.host or not url.host.strip()
                       or not url.database or not url.database.strip()
                       or (url.port is not None and not 1 <= url.port <= 65535)):
        raise ValueError('Complete site PostgreSQL credentials are required')
    return mapped, url


def _host_identity(host: str) -> str:
    return host.lower().rstrip('.')


@dataclass(frozen=True)
class SiteRuntimeRegistry:
    _sites: Mapping[str, SiteRuntime] = field(repr=False)
    cache_resources: CacheResources | None = field(default=None, repr=False)

    def __post_init__(self):
        sites = dict(self._sites)
        owners = {}
        for site in sites.values():
            cache = getattr(site.database, '_public_cache', None)
            owner = getattr(cache, 'resources', None)
            if owner is not None:
                owners[id(owner)] = owner
        owner = self.cache_resources
        if owner is None and len(owners) == 1:
            owner = next(iter(owners.values()))
        if owners and (owner is None or any(candidate is not owner for candidate in owners.values())):
            raise ValueError('Cached site repositories must share one cache resource owner')
        object.__setattr__(self, 'cache_resources', owner)
        object.__setattr__(self, '_sites', MappingProxyType(sites))

    @classmethod
    def from_environment(cls, tenants: TenantRegistry, environ: Mapping[str, str] | None = None, *, cache_resources=None):
        """Validate every target before creating pools; never connect or change schema."""
        env = dict(os.environ if environ is None else environ)
        resources = cache_resources or CacheResources(CacheSettings.from_environment(env))
        backend = env.get('DATABASE_BACKEND', '').strip().lower()
        if backend not in {'', 'mock', 'postgres'}:
            raise ValueError('Database backend must be mock or postgres')
        configured = any(key in env for key in ('PGSQL_DB', 'PGSQL_USER', 'PGSQL_PASSWORD', 'PGSQL_HOST', 'PGSQL_PORT'))
        configured = configured or bool(env.get('DATABASE_URL'))
        explicit = any(tenant.database_env_prefix is not None for tenant in tenants.tenants)
        legacy = len(tenants.tenants) == 1 and tenants.tenants[0].id == 'default' and not explicit
        mock = backend == 'mock' or (not backend and not configured and legacy)
        if mock:
            return cls({tenant.id: SiteRuntime(
                tenant=tenant,
                database=MockDatabase(documents={**sample_documents(), **sample_type_documents()}
                                      if tenant.id == 'default' else {}, tenant_id=tenant.id),
                agent_keys=InMemoryAgentKeyStore(),
            ) for tenant in tenants.tenants}, resources)

        environments, identities, logins = {}, set(), set()
        for tenant in tenants.tenants:
            mapped, url = _site_url(tenant, env, legacy)
            cluster = (_host_identity(url.host), url.port or 5432)
            identity, login = (*cluster, url.database), (*cluster, url.username)
            if identity in identities:
                raise ValueError('Sites must use distinct PostgreSQL databases')
            if login in logins:
                raise ValueError('Sites on the same PostgreSQL cluster must use distinct login roles')
            identities.add(identity)
            logins.add(login)
            environments[tenant.id] = mapped
        if len(tenants.tenants) > 1:
            owners = [env.get(tenant.api_key_env, '').strip() for tenant in tenants.tenants]
            if any(not owner for owner in owners) or len(set(owners)) != len(owners):
                raise ValueError('Sites require nonempty, distinct owner API keys')

        sites, engines = {}, []
        try:
            for tenant in tenants.tenants:
                runtime = create_runtime(environments[tenant.id], cache_resources=resources)
                if runtime.engine is None:
                    raise ValueError('A configured PostgreSQL site requires a PostgreSQL runtime')
                engines.append(runtime.engine)
                database = runtime.repository.for_tenant(tenant.id)
                sites[tenant.id] = SiteRuntime(tenant, database,
                                              PostgresAgentKeyStore(database.session_factory), runtime.engine)
        except Exception:
            for engine in engines:
                try:
                    engine.dispose()
                except Exception:
                    pass
            raise ValueError('Could not initialize site database runtimes') from None
        return cls(sites, resources)

    def get(self, site_id: str) -> SiteRuntime:
        return self._sites[site_id]

    def warm_public_caches(self) -> None:
        for site in self._sites.values():
            warm = getattr(site.database, 'warm_public_cache', None)
            if warm is not None:
                try:
                    warm()
                except Exception as error:
                    # An unavailable site's pool must not prevent other domains
                    # from starting. Requests/health retain their normal errors.
                    logger.warning('Public content warmup failed for site %s (%s)', site.tenant.id, type(error).__name__)

    def close(self) -> None:
        """Attempt to dispose every pool, even if one driver fails during cleanup."""
        failed = False
        for site in self._sites.values():
            close_cache = getattr(site.database, 'close_public_cache', None)
            if close_cache is not None:
                try:
                    close_cache()
                except Exception:
                    failed = True
            if site.engine is not None:
                try:
                    site.engine.dispose()
                except Exception:
                    failed = True
        if failed:
            raise RuntimeError('Could not close all site database runtimes') from None
