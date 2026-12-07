"""Explicit, lazy database configuration without schema changes or network access."""

from collections.abc import Mapping
from dataclasses import dataclass, field
import os

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import sessionmaker

from pythoncontent.database import ContentRepository, MockDatabase
from pythoncontent.mock_data import sample_documents, sample_type_documents
from pythoncontent.legacy_schema import legacy_metadata, validate_table_prefix

_PGSQL_KEYS = ('PGSQL_DB', 'PGSQL_USER', 'PGSQL_PASSWORD', 'PGSQL_HOST', 'PGSQL_PORT')
_LOCAL_HOSTS = {'localhost', '127.0.0.1', '::1'}
_SSLMODES = {'disable', 'allow', 'prefer', 'require', 'verify-ca', 'verify-full'}


@dataclass(frozen=True)
class DatabaseRuntime:
    repository: ContentRepository = field(repr=False)
    engine: Engine | None = field(default=None, repr=False)


def get_database_url(environ: Mapping[str, str] | None = None) -> URL:
    """Prefer complete DigitalOcean PGSQL credentials over a leftover local URL."""
    env = os.environ if environ is None else environ
    present = any(key in env for key in _PGSQL_KEYS)
    if present:
        if not all(env.get(key) for key in _PGSQL_KEYS):
            raise ValueError('Complete PGSQL database credentials are required')
        try:
            port = int(env['PGSQL_PORT'])
            if not 1 <= port <= 65535:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError('PGSQL database port must be between 1 and 65535') from None
        url = URL.create('postgresql+psycopg', username=env['PGSQL_USER'], password=env['PGSQL_PASSWORD'],
                         host=env['PGSQL_HOST'], port=port, database=env['PGSQL_DB'])
    else:
        raw_url = env.get('DATABASE_URL')
        if not raw_url:
            raise ValueError('PostgreSQL database configuration is required')
        try:
            url = make_url(raw_url)
            if url.get_backend_name() not in {'postgres', 'postgresql'} or not url.host or not url.database:
                raise ValueError
            url = url.set(drivername='postgresql+psycopg')
        except Exception:
            # SQLAlchemy parsing errors may include the supplied credential string.
            raise ValueError('Invalid PostgreSQL database URL') from None
    sslmode = url.query.get('sslmode') or env.get('PGSQL_SSLMODE') or ('prefer' if url.host in _LOCAL_HOSTS else 'require')
    if sslmode not in _SSLMODES:
        raise ValueError('Invalid PostgreSQL SSL mode')
    return url.update_query_dict({'sslmode': sslmode})


def create_runtime(environ: Mapping[str, str] | None = None, *, cache_resources=None) -> DatabaseRuntime:
    """Construct a repository; connecting and applying schema are explicit operations."""
    env = os.environ if environ is None else environ
    backend = env.get('DATABASE_BACKEND', '').strip().lower()
    if backend not in {'', 'mock', 'postgres'}:
        raise ValueError('Database backend must be mock or postgres')
    configured = any(key in env for key in _PGSQL_KEYS) or bool(env.get('DATABASE_URL'))
    if backend == 'mock' or (not backend and not configured):
        return DatabaseRuntime(MockDatabase(documents={**sample_documents(), **sample_type_documents()}))
    table_prefix = validate_table_prefix(env.get('DB_TABLE_PREFIX', ''))
    from pythoncontent.legacy_database import LegacyPostgresDatabase
    from pythoncontent.read_cache import PublicReadCache

    read_cache = PublicReadCache.from_environment(env, resources=cache_resources)
    engine = create_engine(get_database_url(env), pool_pre_ping=True, pool_size=5, max_overflow=5,
                           connect_args={'connect_timeout': 10, 'application_name': 'pythoncontent'})
    return DatabaseRuntime(LegacyPostgresDatabase(sessionmaker(bind=engine), table_prefix=table_prefix, read_cache=read_cache), engine)


def initialize_schema(engine: Engine, table_prefix: str = '') -> None:
    """Create missing original content tables and the separate agent credential table."""
    from pythoncontent.agent_keys import AgentApiKey

    legacy_metadata(table_prefix).create_all(engine)
    AgentApiKey.__table__.create(engine, checkfirst=True)
