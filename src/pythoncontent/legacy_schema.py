"""Original Laravel public-content tables, mapped to PostgreSQL scalar types.

Column names, nullability, defaults and declared relationships follow biog.sql.
MySQL tinyint maps to SMALLINT and timestamp to a timezone-naive TIMESTAMP, as
in the lossless relational copy. No content JSON/document storage is created.
"""

import re

from sqlalchemy.sql.elements import conv

from sqlalchemy import (Column, Date, DateTime, ForeignKey, Index, Integer,
                        MetaData, SmallInteger, String, Table, Text, text)


def validate_table_prefix(prefix: str) -> str:
    if not isinstance(prefix, str) or (prefix and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,49}', prefix)):
        raise ValueError('Invalid database table prefix')
    return prefix


def legacy_metadata(table_prefix: str = '') -> MetaData:
    """Build metadata without inspecting a database or loading environment values."""
    prefix = validate_table_prefix(table_prefix)
    metadata = MetaData()

    def column(name, kind, *, nullable=True, default=None, **kwargs):
        return Column(name, kind, nullable=nullable,
                      server_default=text(default) if default is not None else None, **kwargs)

    def ident():
        return Column('id', Integer, primary_key=True, autoincrement=True)

    def created(default='CURRENT_TIMESTAMP'):
        return column('created', DateTime, default=default)

    def table(name, *columns):
        return Table(prefix + name, metadata, *columns)

    def reference(name, target, **actions):
        return Column(name, Integer, ForeignKey(prefix + target + '.id', **actions),
                      nullable=name != 'content_id' and name != 'attributekey_id' and name != 'tag_id')

    user = table('user', ident(), column('username', String(45)), column('usergroup_id', Integer),
        column('type', String(45)), column('firstName', String(100)), column('lastName', String(100)),
        column('userUrl', String(255)), column('email', String(255)), column('password', Text),
        column('ipAddress', String(45)), column('published', SmallInteger, default='0'),
        column('lastModified', Date), created(), column('deleted_at', DateTime),
        column('remember_token', String(255)), column('code', String(255)))
    content = table('content', ident(), column('unique', SmallInteger), column('image_id', Integer),
        reference('user_id', 'user', ondelete='NO ACTION', onupdate='NO ACTION'),
        column('version_id', Integer), column('content_category_id', Integer), column('content_parent_id', Integer),
        column('seoUrl', String(255), nullable=False), column('type', String(45)), column('uuid', String(255)),
        column('entityId', String(255)), column('title', String(255)), column('keywords', String(255)),
        *(column(name, Integer, default='0') for name in ('upVotes', 'downVotes', 'netVotes', 'hits')),
        column('comment', Text), column('displayAds', SmallInteger, default='0'),
        column('published', SmallInteger, default='1'), column('locked', SmallInteger, default='0'),
        column('lastModified', Date), created(), column('deleted_at', DateTime),
        column('editable', SmallInteger, default='0'), column('noIndex', SmallInteger, default='0'),
        column('timelineDate', Date), column('showTimeline', SmallInteger, default='0'),
        column('timelinePrecision', String(45)), column('addAttribute', SmallInteger, default='0'))
    version = table('version', ident(), reference('content_id', 'content', ondelete='NO ACTION', onupdate='NO ACTION'),
        column('versionCount', Integer), column('summary', Text), column('detail', Text), column('markdown', Text),
        column('createdby_user_id', Integer), column('reviewDate', Date), column('status', SmallInteger),
        created(), column('comment', Text))
    attributekey = table('attributekey', ident(), column('uniqueKey', String(100), nullable=False),
        column('displayText', String(255)), column('editable', SmallInteger), column('schemaLabel', String(255)),
        column('public', SmallInteger, default='1'), column('sameAs', Integer), column('orderBy', Integer),
        column('deleted_at', DateTime))
    attribute = table('attribute', ident(), column('content_id', Integer, nullable=False),
        reference('attributekey_id', 'attributekey', ondelete='CASCADE', onupdate='CASCADE'),
        column('link_content_id', Integer), column('value', Text), column('source', Text),
        column('verified', SmallInteger), column('flag', SmallInteger, default='0'), created(),
        column('removed', SmallInteger), column('published', SmallInteger, default='1'), column('comment', Text))
    table('image', ident(), column('content_id', Integer), column('fileName', String(255)),
        column('fileLocation', String(255)), column('fileType', String(100)), column('remoteUrl', String(255)),
        column('title', String(255)), column('caption', String(255)), column('detail', Text), created(),
        column('processed', SmallInteger), column('published', SmallInteger), column('s3Url', String(255)))
    tag = table('tag', ident(), column('seoUrl', String(255)), column('title', String(255)),
        column('count', Integer), column('published', SmallInteger, default='1'), created(default=None),
        column('dbpediaLink', String(255)), column('dbpedia', Text), column('processed', SmallInteger, default='0'))
    content_tag = table('content_tag', Column('content_id', Integer, primary_key=True),
        Column('tag_id', Integer, ForeignKey(prefix + 'tag.id', ondelete='NO ACTION', onupdate='NO ACTION'),
               primary_key=True))
    for name, target, names, unique in (
        ('fk_content_user1_idx', content, ('user_id',), False),
        ('fk_version_content_idx', version, ('content_id',), False),
        ('fk_attribute_content1_idx', attribute, ('content_id',), False),
        ('fk_attribute_attributekey1_idx', attribute, ('attributekey_id',), False),
        ('text_UNIQUE', tag, ('seoUrl',), True),
        ('fk_content_has_tag_tag1_idx', content_tag, ('tag_id',), False),
        ('fk_content_has_tag_content1_idx', content_tag, ('content_id',), False),
    ):
        Index(conv(prefix + name), *(target.c[name] for name in names), unique=unique)
    return metadata
