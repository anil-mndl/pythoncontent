"""PostgreSQL storage for self-contained JSONB content; no relationship tables."""

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, Index, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Document(Base):
    """The data field owns complete content and embedded related-card snapshots."""

    __tablename__ = "documents"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[str] = mapped_column(String(63), nullable=False, default="default", server_default="default")
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    __table_args__ = (
        CheckConstraint("tenant_id ~ '^[a-z][a-z0-9_-]{0,62}$'", name="ck_documents_tenant_id"),
        CheckConstraint("jsonb_typeof(data) = 'object'", name="ck_documents_object"),
        CheckConstraint(
            "data ?& ARRAY['schema_version', 'kind', 'slug'] "
            "AND jsonb_typeof(data->'schema_version') = 'number' "
            "AND data->>'schema_version' = '1' "
            "AND jsonb_typeof(data->'kind') = 'string' "
            "AND data->>'kind' IN ('biography', 'article', 'product') "
            "AND jsonb_typeof(data->'slug') = 'string' "
            "AND data->>'slug' ~ '^[a-z0-9]+(-[a-z0-9]+)*$'",
            name="ck_documents_identity",
        ),
        Index("uq_documents_tenant_kind_slug", tenant_id, data["kind"].astext, data["slug"].astext, unique=True),
    )


class ContentAlias(Base):
    """Tenant-local original paths pointing to canonical typed content."""

    __tablename__ = "content_aliases"

    tenant_id: Mapped[str] = mapped_column(String(63), primary_key=True)
    path: Mapped[str] = mapped_column(String(2048), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    slug: Mapped[str] = mapped_column(String(255), nullable=False)

    __table_args__ = (
        CheckConstraint("tenant_id ~ '^[a-z][a-z0-9_-]{0,62}$'", name="ck_content_aliases_tenant_id"),
        CheckConstraint("kind IN ('biography', 'article', 'product')", name="ck_content_aliases_kind"),
        CheckConstraint("slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name="ck_content_aliases_slug"),
        CheckConstraint("length(path) BETWEEN 1 AND 2048 AND left(path, 1) = '/' AND left(path, 2) <> '//'", name="ck_content_aliases_path"),
    )
