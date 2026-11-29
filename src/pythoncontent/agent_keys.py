"""Tenant-bound agent keys. Persist digests; return plaintext only at issue/rotation."""

from collections.abc import Callable
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import hmac
import re
import secrets
from threading import RLock
from typing import Annotated, Protocol
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import CheckConstraint, DateTime, JSON, String, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column

from pythoncontent.models import Base


class ContentScope(StrEnum):
    READ = 'content:read'
    CREATE = 'content:create'
    UPDATE = 'content:update'
    DELETE = 'content:delete'


TenantId = Annotated[str, Field(strict=True, min_length=1, max_length=63)]
KeyName = Annotated[str, Field(strict=True, min_length=1, max_length=100)]


def validate_tenant(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,62}', tenant_id):
        raise ValueError('Invalid tenant ID')
    return tenant_id


class AgentKeyRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: KeyName
    scopes: Annotated[tuple[ContentScope, ...], Field(min_length=1, max_length=4)]
    expires_at: AwareDatetime | None = None

    @field_validator('name')
    @classmethod
    def valid_name(cls, value):
        if not value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError('Use a nonempty key name without control characters')
        return value.strip()

    @field_validator('scopes')
    @classmethod
    def unique_scopes(cls, value):
        return tuple(dict.fromkeys(value))


class AgentKeyMetadata(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    id: UUID
    tenant_id: TenantId
    name: KeyName
    scopes: tuple[ContentScope, ...]
    created_at: AwareDatetime
    expires_at: AwareDatetime | None = None
    revoked_at: AwareDatetime | None = None

    _valid_tenant = field_validator('tenant_id')(validate_tenant)


class IssuedAgentKey(AgentKeyMetadata):
    secret: str = Field(repr=False)


class AgentKeyStore(Protocol):
    def issue(self, tenant_id: str, name: str, scopes, expires_at: datetime | None = None) -> IssuedAgentKey: ...
    def list(self, tenant_id: str) -> list[AgentKeyMetadata]: ...
    def revoke(self, tenant_id: str, key_id: UUID) -> bool: ...
    def rotate(self, tenant_id: str, key_id: UUID) -> IssuedAgentKey | None: ...
    def authenticate(self, tenant_id: str, secret: str) -> AgentKeyMetadata | None: ...


SECRET_PATTERN = re.compile(r'pc_agent_([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.([A-Za-z0-9_-]{43})')


def agent_secret_id(secret: str | None) -> UUID | None:
    if not isinstance(secret, str):
        return None
    match = SECRET_PATTERN.fullmatch(secret)
    return UUID(match[1]) if match else None


def _secret(key_id: UUID) -> str:
    return f'pc_agent_{key_id}.{secrets.token_urlsafe(32)}'


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _active(metadata: AgentKeyMetadata) -> bool:
    return metadata.revoked_at is None and (
        metadata.expires_at is None or metadata.expires_at > datetime.now(timezone.utc)
    )


def _key_id(key_id) -> UUID | None:
    try:
        return UUID(str(key_id))
    except (ValueError, TypeError, AttributeError):
        return None


class InMemoryAgentKeyStore:
    def __init__(self):
        self._records: dict[UUID, tuple[AgentKeyMetadata, str]] = {}
        self._lock = RLock()

    def issue(self, tenant_id, name, scopes, expires_at=None):
        validate_tenant(tenant_id)
        request = AgentKeyRequest(name=name, scopes=scopes, expires_at=expires_at)
        metadata = AgentKeyMetadata(id=uuid4(), tenant_id=tenant_id,
                                    created_at=datetime.now(timezone.utc), **request.model_dump())
        secret = _secret(metadata.id)
        with self._lock:
            self._records[metadata.id] = (metadata, _digest(secret))
        return IssuedAgentKey(**metadata.model_dump(), secret=secret)

    def list(self, tenant_id):
        validate_tenant(tenant_id)
        with self._lock:
            return [metadata for metadata, _ in self._records.values() if metadata.tenant_id == tenant_id]

    def revoke(self, tenant_id, key_id):
        validate_tenant(tenant_id)
        with self._lock:
            record = self._records.get(_key_id(key_id))
            if record is None or record[0].tenant_id != tenant_id:
                return False
            metadata, digest = record
            if metadata.revoked_at is None:
                metadata = metadata.model_copy(update={'revoked_at':datetime.now(timezone.utc)})
                self._records[metadata.id] = (metadata, digest)
            return True

    def rotate(self, tenant_id, key_id):
        validate_tenant(tenant_id)
        with self._lock:
            record = self._records.get(_key_id(key_id))
            if record is None or record[0].tenant_id != tenant_id or not _active(record[0]):
                return None
            metadata = record[0]
            secret = _secret(metadata.id)
            self._records[metadata.id] = (metadata, _digest(secret))
        return IssuedAgentKey(**metadata.model_dump(), secret=secret)

    def authenticate(self, tenant_id, secret):
        validate_tenant(tenant_id)
        key_id = agent_secret_id(secret)
        if key_id is None:
            return None
        with self._lock:
            record = self._records.get(key_id)
            if record is None or record[0].tenant_id != tenant_id or not _active(record[0]):
                return None
            return record[0] if hmac.compare_digest(record[1], _digest(secret)) else None


# Registered with the application Base; runtime explicitly creates this table only.
class AgentApiKey(Base):
    __tablename__ = 'agent_api_keys'

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(63), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    scopes: Mapped[list[str]] = mapped_column(JSON().with_variant(JSONB, 'postgresql'), nullable=False)
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("tenant_id ~ '^[a-z][a-z0-9_-]{0,62}$'", name='ck_agent_api_keys_tenant_id').ddl_if(dialect='postgresql'),
    )


def _metadata(row: AgentApiKey) -> AgentKeyMetadata:
    def aware(value):
        # SQLite is useful for local validation and returns UTC timestamps naive.
        return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value
    return AgentKeyMetadata(id=row.id, tenant_id=row.tenant_id, name=row.name, scopes=row.scopes,
                            created_at=aware(row.created_at), expires_at=aware(row.expires_at),
                            revoked_at=aware(row.revoked_at))


class PostgresAgentKeyStore:
    def __init__(self, session_factory: Callable[[], Session]):
        self.session_factory = session_factory

    def issue(self, tenant_id, name, scopes, expires_at=None):
        validate_tenant(tenant_id)
        request = AgentKeyRequest(name=name, scopes=scopes, expires_at=expires_at)
        metadata = AgentKeyMetadata(id=uuid4(), tenant_id=tenant_id,
                                    created_at=datetime.now(timezone.utc), **request.model_dump())
        secret = _secret(metadata.id)
        with self.session_factory() as session, session.begin():
            session.add(AgentApiKey(**metadata.model_dump(), secret_hash=_digest(secret)))
        return IssuedAgentKey(**metadata.model_dump(), secret=secret)

    def list(self, tenant_id):
        validate_tenant(tenant_id)
        with self.session_factory() as session:
            statement = select(AgentApiKey).where(AgentApiKey.tenant_id == tenant_id).order_by(AgentApiKey.created_at, AgentApiKey.id)
            return [_metadata(row) for row in session.scalars(statement)]

    def revoke(self, tenant_id, key_id):
        validate_tenant(tenant_id)
        key_id = _key_id(key_id)
        if key_id is None:
            return False
        with self.session_factory() as session, session.begin():
            statement = select(AgentApiKey).where(AgentApiKey.tenant_id == tenant_id, AgentApiKey.id == key_id).with_for_update()
            row = session.scalar(statement)
            if row is None:
                return False
            if row.revoked_at is None:
                row.revoked_at = datetime.now(timezone.utc)
            return True

    def rotate(self, tenant_id, key_id):
        validate_tenant(tenant_id)
        key_id = _key_id(key_id)
        if key_id is None:
            return None
        with self.session_factory() as session, session.begin():
            statement = select(AgentApiKey).where(AgentApiKey.tenant_id == tenant_id, AgentApiKey.id == key_id).with_for_update()
            row = session.scalar(statement)
            if row is None or not _active(_metadata(row)):
                return None
            metadata = _metadata(row)
            secret = _secret(row.id)
            row.secret_hash = _digest(secret)
        return IssuedAgentKey(**metadata.model_dump(), secret=secret)

    def authenticate(self, tenant_id, secret):
        validate_tenant(tenant_id)
        key_id = agent_secret_id(secret)
        if key_id is None:
            return None
        # A new session/read on every request makes revocation effective immediately.
        with self.session_factory() as session:
            statement = select(AgentApiKey).where(AgentApiKey.tenant_id == tenant_id, AgentApiKey.id == key_id)
            row = session.scalar(statement)
            if row is None:
                return None
            metadata = _metadata(row)
            return metadata if _active(metadata) and hmac.compare_digest(row.secret_hash, _digest(secret)) else None


def build_agent_key_store(repository) -> AgentKeyStore:
    from pythoncontent.database import MockDatabase, PostgresDatabase
    from pythoncontent.legacy_database import LegacyPostgresDatabase
    from pythoncontent.content_items_database import ContentItemsDatabase
    if isinstance(repository, (PostgresDatabase, LegacyPostgresDatabase, ContentItemsDatabase)):
        return PostgresAgentKeyStore(repository.session_factory)
    if isinstance(repository, MockDatabase):
        return InMemoryAgentKeyStore()
    raise TypeError('Agent credentials require a supported content repository')
