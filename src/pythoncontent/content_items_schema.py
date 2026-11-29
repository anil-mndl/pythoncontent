"""Schema of the existing content_items table; no content migration is implied."""
from sqlalchemy import Boolean, Column, DateTime, Index, Integer, JSON, MetaData, String, Table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql.elements import conv

from pythoncontent.legacy_schema import validate_table_prefix


def content_items_metadata(table_prefix: str = '') -> MetaData:
    prefix = validate_table_prefix(table_prefix)
    metadata = MetaData()
    table = Table(prefix + 'content_items', metadata,
        Column('id', Integer, primary_key=True, autoincrement=True),
        Column('kind', String(9), nullable=False),
        Column('slug', String(255), nullable=False),
        Column('document', JSON().with_variant(JSONB, 'postgresql'), nullable=False),
        Column('is_published', Boolean, nullable=False),
        Column('published_at', DateTime(timezone=True), nullable=False),
        Column('created_at', DateTime(timezone=True), nullable=False),
        Column('updated_at', DateTime(timezone=True), nullable=False))
    for name in ('kind', 'slug', 'is_published', 'published_at'):
        Index(conv(prefix + 'ix_content_items_' + name), table.c[name], unique=name == 'slug')
    return metadata
