"""Transactional repository over the original Laravel public content tables.

Laravel columns remain the source of truth. Small private EAV presentation fields
retain API-only shapes (section identifiers, S3 variants, prices, etc.). Each such
field records its native dependencies so later Laravel edits immediately win.
No document/alias store or private account table is queried or reflected.
"""
from collections.abc import Callable
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta
import hashlib
from html import escape
from functools import wraps
import json
import re
from threading import RLock
from typing import Any

from sqlalchemy import Engine, MetaData, String, Table, delete, func, insert, select, text, update
from sqlalchemy.orm import Session

from pythoncontent.content_schema import CONTENT_MODELS, validated_document
from pythoncontent.content_versions import ContentAlreadyExists, ContentNotFound, ContentPreconditionFailed, document_etag
from pythoncontent.database import _validate_alias_path, _validate_kind, _validate_tenant_id, _validated_biography
from pythoncontent.legacy_documents import _Body, convert_legacy
from pythoncontent.public_catalog import PublicCatalog
from pythoncontent.read_cache import PublicReadCache
from pythoncontent.link_discovery import plain_text

_TABLES = ('content', 'version', 'attribute', 'attributekey', 'image', 'tag', 'content_tag')
_META = '__pythoncontent_v1__'


def _digest(value):
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _public(row):
    return row.get('published') in (1, True, '1') and not row.get('deleted_at')


def _latest(rows, identifier):
    versions = [row for row in rows if row.get('content_id') == identifier and row.get('status') in (1, True, '1')]
    return max(versions, key=lambda row: (str(row.get('created') or ''), row['id']), default={})


def _serialized_projection(method):
    @wraps(method)
    def serialized(self, *args, **kwargs):
        with self._public_cache.resources.build_lock:
            return method(self, *args, **kwargs)
    return serialized


class LegacyPostgresDatabase:
    """A per-site relational repository; the engine supplies site isolation."""

    backend = 'postgres'

    def __init__(self, session_factory: Callable[[], Session], tenant_id='default', table_prefix='', read_cache=None):
        _validate_tenant_id(tenant_id)
        if not isinstance(table_prefix, str) or (table_prefix and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,49}', table_prefix) is None):
            raise ValueError('Table prefix must be empty or a safe identifier of at most 50 characters')
        self.session_factory = session_factory
        self.tenant_id = tenant_id
        self.table_prefix = table_prefix
        self._tables = None
        self._schema_state = {'tables': None}
        self._reflection_lock = RLock()
        self._request_scope = False
        self._request_projection = None
        self._public_request = False
        self._public_cache = read_cache if read_cache is not None else PublicReadCache()

    def for_tenant(self, tenant_id):
        _validate_tenant_id(tenant_id)
        if tenant_id == self.tenant_id:
            return self
        view = type(self)(self.session_factory, tenant_id=tenant_id, table_prefix=self.table_prefix,
                          read_cache=self._public_cache.empty_copy())
        view._tables = self._tables
        view._schema_state = self._schema_state
        view._reflection_lock = self._reflection_lock
        return view

    def for_request(self):
        """Reuse one projection within a request; every new request reads source."""
        view = type(self)(self.session_factory, tenant_id=self.tenant_id, table_prefix=self.table_prefix,
                          read_cache=self._public_cache)
        view._tables = self._tables
        view._schema_state = self._schema_state
        view._reflection_lock = self._reflection_lock
        view._request_scope = True
        return view

    def for_public_request(self):
        view = self.for_request()
        view._public_request = True
        return view

    def warm_public_cache(self):
        if self._public_cache.warmup and self._public_cache.ttl_seconds > 0:
            self._public_cache.get(self._load_snapshot)

    def close_public_cache(self):
        self._public_cache.close()

    def _invalidate_public_reads(self):
        self._request_projection = None
        self._public_cache.invalidate()

    @contextmanager
    def _read_session(self):
        with self.session_factory() as session:
            get_bind = getattr(session, 'get_bind', None)
            bind = get_bind() if get_bind is not None else None
            if isinstance(bind, Engine) and bind.dialect.name == 'postgresql':
                # One source snapshot across batched reads. Externally supplied
                # connections keep their caller-owned transaction/isolation.
                session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
            yield session

    @_serialized_projection
    def _load_snapshot(self):
        with self._read_session() as session:
            get_bind = getattr(session, 'get_bind', None)
            if get_bind is not None and get_bind().dialect.name == 'postgresql':
                return self._load_streamed_snapshot(session)
            return self._snapshot_from_rows(self._read(session))

    def _load_streamed_snapshot(self, session):
        # Retain only the prepared documents, not a second decoded copy of all
        # seven source tables alongside the old cached catalog during refresh.
        from pythoncontent.relational_reads import RelationalReader
        reader = RelationalReader(self, session)
        projection, category_aliases, editorial_records = [], [], []
        aliases, discovery_metadata = {}, {}
        for documents, rows in reader.batches(related=True):
            projection.extend(documents)
            metadata, editorial = reader.metadata(documents, rows)
            discovery_metadata.update(metadata)
            editorial_records.extend(editorial)
            for alias in reader.aliases(documents):
                aliases.setdefault(alias['path'], alias)
            for identifier, document in documents:
                if document['kind'] != 'biography':
                    continue
                native = reader.by_id[identifier]
                category = reader.by_id.get(native.get('content_category_id'), {})
                if category.get('type') == 'category' and not category.get('deleted_at'):
                    category_aliases.append((category.get('seoUrl'), document['category']))
        return PublicCatalog((projection, list(aliases.values())), category_aliases=category_aliases,
                             discovery_metadata=discovery_metadata, editorial_records=editorial_records,
                             popularity_available='hits' in self._tables['content'].c)

    def _snapshot_from_rows(self, rows):
        projection = self._project(rows)
        native = {row['id']: row for row in rows['content']}
        versions = {}
        for version in rows['version']:
            if version.get('status') not in (1, True, '1'):
                continue
            current = versions.get(version['content_id'], {})
            if (str(version.get('created') or ''), version['id']) > (str(current.get('created') or ''), current.get('id', 0)):
                versions[version['content_id']] = version
        category_aliases = []
        discovery_metadata = {}
        editorial_records = []
        for identifier, document in projection[0]:
            row = native[identifier]
            version = versions.get(identifier, {})
            discovery_metadata[(document['kind'], document['slug'])] = {
                'aliases': [str(row.get('uuid') or '').replace('_', ' '), row.get('seoTitle') or ''],
                'keywords': [word.strip() for word in plain_text(row.get('keywords')).split(',') if word.strip()],
                'published_at': row.get('created'),
                'linkable': bool(_Body().finish(version.get('detail') or version.get('markdown'))[0]),
            }
            editorial_records.append({
                'kind': document['kind'], 'slug': document['slug'],
                'title': document.get('title', document.get('name', '')),
                'hits': row.get('hits'), 'locked': row.get('locked'), 'no_index': row.get('noIndex'),
                'updated_at': document.get('updated', {}).get('date'), 'approved_at': version.get('created'),
                'linkable': discovery_metadata[(document['kind'], document['slug'])]['linkable'],
            })
            if document['kind'] != 'biography':
                continue
            category = native.get(native[identifier].get('content_category_id'), {})
            if category.get('type') == 'category' and not category.get('deleted_at'):
                category_aliases.append((category.get('seoUrl'), document['category']))
        return PublicCatalog(projection, category_aliases=category_aliases, discovery_metadata=discovery_metadata,
                             editorial_records=editorial_records,
                             popularity_available=self._tables is not None and 'hits' in self._tables['content'].c)

    def _snapshot(self):
        if self._request_scope and self._request_projection is not None:
            return self._request_projection
        result = self._public_cache.get(self._load_snapshot) if self._public_request else self._load_snapshot()
        if self._request_scope:
            self._request_projection = result
        return result

    def _reflect(self, session):
        with self._reflection_lock:
            if self._schema_state['tables'] is None:
                metadata = MetaData()
                self._schema_state['tables'] = {name: Table(self.table_prefix + name, metadata, autoload_with=session.connection(), resolve_fks=False) for name in _TABLES}
            self._tables = self._schema_state['tables']
        return self._tables

    def _read(self, session):
        tables = self._reflect(session)
        if session.get_bind().dialect.name == 'postgresql':
            # One remote round trip; this JSON is a transport aggregate only.
            # Nothing is stored, and only the seven public tables are inspected.
            quote = session.get_bind().dialect.identifier_preparer.quote
            expressions = []
            for name, table in tables.items():
                order = ', '.join('t.' + quote(column.name) for column in table.primary_key.columns)
                expressions.append("'" + name + "', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY " + order + ') FROM ' + quote(table.name) + " AS t), '[]'::jsonb)")
            return session.execute(text('SELECT jsonb_build_object(' + ', '.join(expressions) + ')')).scalar_one()
        return {name: [dict(row) for row in session.execute(select(table).order_by(*table.primary_key.columns)).mappings()] for name, table in tables.items()}

    @staticmethod
    def _dependencies(rows, identifier, field):
        content = next(row for row in rows['content'] if row['id'] == identifier)
        version = _latest(rows['version'], identifier)
        keys = {row['id']: row for row in rows['attributekey'] if not str(row.get('uniqueKey', '')).startswith(_META)}
        attributes = [dict(attribute, _key=keys[attribute['attributekey_id']]) for attribute in rows['attribute'] if attribute.get('content_id') == identifier and attribute.get('attributekey_id') in keys]
        category = next((row for row in rows['content'] if row['id'] == content.get('content_category_id')), {})
        body = [version.get('detail'), version.get('markdown')]
        if field in {'title', 'name'}:
            return content.get('title')
        if field == 'summary':
            return [version.get('summary'), body if not version.get('summary') else None]
        if field in {'sections', 'intro', 'reading_minutes'}:
            return [body, version.get('summary')]
        if field in {'facts', 'specifications'}:
            return attributes
        if field in {'category', 'subtitle', 'role'}:
            return [category, attributes]
        if field in {'cover', 'images'}:
            return [content.get('image_id'), [image for image in rows['image'] if image.get('content_id') == identifier or image['id'] == content.get('image_id')]]
        if field == 'tags':
            tag_ids = {link['tag_id'] for link in rows['content_tag'] if link['content_id'] == identifier}
            return [tag for tag in rows['tag'] if tag['id'] in tag_ids]
        if field == 'seo':
            return [content.get('title'), content.get('keywords') if content.get('type') == 'biography' else None,
                    version.get('summary'), body if not version.get('summary') else None]
        if field == 'updated':
            metadata_keys = {row['id'] for row in rows['attributekey']
                             if str(row.get('uniqueKey', '')).startswith(_META)}
            versions = [[row['id'], row.get('created')] for row in rows['version'] if row.get('content_id') == identifier]
            dates = [[row['id'], row.get('created')] for row in rows['attribute']
                     if row.get('content_id') == identifier and row.get('attributekey_id') not in metadata_keys]
            image = next((row for row in rows['image'] if row['id'] == content.get('image_id')), {})
            video = min((row for row in rows['content'] if row.get('content_parent_id') == identifier and row.get('type') == 'video'),
                        key=lambda row: row['id'], default={})
            return [content.get('lastModified'), content.get('created_at'), content.get('created'), versions, dates,
                    [image.get('id'), image.get('created')], [video.get('id'), video.get('created')]]
        if field == 'sources':
            return [body, attributes]
        if field in {'videos', 'timeline'}:
            children = [row for row in rows['content'] if row.get('content_parent_id') == identifier and row.get('type') == ('video' if field == 'videos' else 'timeline')]
            return [[child, _latest(rows['version'], child['id'])] for child in children]
        # Editorial fields without a Laravel equivalent have no native dependency.
        return None

    def _project(self, rows, *, canonical=None, selected_ids=None):
        conversion = convert_legacy(rows, canonical=canonical, selected_ids=selected_ids)
        candidates = sorted((row for row in rows['content'] if _public(row) and row.get('type') in {'biography', 'static', 'article', 'product'} and (selected_ids is None or row['id'] in selected_ids)), key=lambda row: row['id'])
        keys = {row['id']: row.get('uniqueKey', '') for row in rows['attributekey'] if row.get('public') in (0, False, '0') and not row.get('deleted_at')}
        metadata = {}
        for attribute in sorted(rows['attribute'], key=lambda row: row['id']):
            key = keys.get(attribute.get('attributekey_id'), '')
            if key.startswith(_META) and _public(attribute) and not attribute.get('removed') and not attribute.get('flag'):
                metadata.setdefault(attribute['content_id'], {})[key[len(_META):]] = attribute.get('value')
        result = []
        for native, document in zip(candidates, conversion.documents, strict=True):
            for field, encoded in metadata.get(native['id'], {}).items():
                if field not in CONTENT_MODELS[document['kind']].model_fields or field in {'kind', 'slug', 'schema_version'}:
                    continue
                try:
                    value = json.loads(encoded)
                    if not isinstance(value, dict):
                        continue
                    matches = value.get('native') == _digest(self._dependencies(rows, native['id'], field))
                    if not matches:
                        continue
                    candidate = dict(document)
                    if value.get('present'):
                        candidate[field] = value['value']
                    else:
                        candidate.pop(field, None)
                    document = validated_document(candidate)
                except (TypeError, ValueError, KeyError):
                    # A malformed optional presentation row never hides native text.
                    continue
            # Conversion validates every record; each applied override was also
            # validated above. Revalidating the entire catalog adds no safety.
            result.append((native['id'], document))
        return result, conversion.aliases

    def ping(self):
        with self._read_session() as session:
            session.execute(select(self._reflect(session)['content'].c.id).limit(1))
        return True

    def list_content(self, kind=None):
        if kind is not None:
            _validate_kind(kind)
        if self._public_request:
            return self._snapshot().list_content(kind)
        from pythoncontent.relational_reads import RelationalReader
        with self._read_session() as session:
            reader = RelationalReader(self, session)
            return [document for documents, _ in reader.batches(kind, related=True) for _, document in documents]

    def link_discovery(self):
        if self._public_request:
            return self._snapshot().link_discovery()
        from pythoncontent.relational_reads import RelationalDiscovery
        return RelationalDiscovery(self)

    def editorial_queue(self):
        if self._public_request:
            return self._snapshot().editorial_queue()
        from pythoncontent.relational_reads import RelationalReader
        from pythoncontent.editorial_queue import EditorialQueue
        with self._read_session() as session:
            reader = RelationalReader(self, session)
            if 'hits' not in self._tables['content'].c:
                return EditorialQueue([], popularity_available=False)
            records = []
            for documents, rows in reader.batches():
                _, editorial = reader.metadata(documents, rows)
                records.extend(editorial)
            return EditorialQueue(records, popularity_available=True)

    def get_content(self, kind, slug):
        _validate_kind(kind)
        if self._public_request:
            return self._snapshot().get_content(kind, slug)
        from pythoncontent.relational_reads import RelationalReader
        with self._read_session() as session:
            return RelationalReader(self, session).get(kind, slug)[1]

    def get_alias(self, path):
        _validate_alias_path(path)
        if self._public_request:
            return self._snapshot().get_alias(path)
        from pythoncontent.relational_reads import RelationalReader
        with self._read_session() as session:
            reader = RelationalReader(self, session)
            for alias in reader.aliases((identifier, None) for identifier in reader.slugs):
                if alias['path'] == path:
                    return {'kind':alias['kind'], 'slug':alias['slug']}
        return None

    def _catalog(self):
        return self._snapshot()

    def category_counts(self):
        return self._catalog().category_counts()

    def get_category_alias(self, slug):
        return self._snapshot().get_category_alias(slug)

    def get_fact_alias(self, key, value):
        return self._snapshot().get_fact_alias(key, value)

    def browse(self, **options):
        if self._public_request:
            return self._catalog().browse(**options)
        from pythoncontent.relational_reads import RelationalReader
        with self._read_session() as session:
            return RelationalReader(self, session).browse(**options)

    def browse_recent(self, *, page_size=20):
        return self._snapshot().browse_recent(page_size=page_size)

    def home_sections(self, **options):
        return self._snapshot().home_sections(**options)

    def list_content_summaries(self, kind=None, query='', page=1, page_size=20):
        if self._public_request:
            return self._catalog().list_content_summaries(kind, query, page, page_size)
        from pythoncontent.relational_reads import RelationalReader
        with self._read_session() as session:
            return RelationalReader(self, session).summaries(kind, query, page, page_size)

    def get_by_slug(self, slug):
        return self.get_content('biography', slug)

    def list_documents(self):
        return self.list_content('biography')

    def _serialize_writers(self, session):
        if session.get_bind().dialect.name == 'postgresql':
            # Original content has no unique (type, seoUrl) constraint. A stable
            # transaction lock also serializes competing creates and imports.
            lock_id = int.from_bytes(hashlib.sha256(('pythoncontent:legacy:' + self.table_prefix).encode()).digest()[:8], 'big', signed=True)
            session.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': lock_id})

    def _insert(self, session, name, **values):
        table = self._tables[name]
        values = self._fit(table, values)
        return session.execute(insert(table).values(**values)).inserted_primary_key[0]

    def _update(self, session, name, identifier, **values):
        table = self._tables[name]
        session.execute(update(table).where(table.c.id == identifier).values(**self._fit(table, values)))

    @staticmethod
    def _fit(table, values):
        # Native short columns are readable previews. Exact API text lives in its
        # individual presentation field and is invalidated by native edits.
        fitted = {}
        for key, value in values.items():
            if key not in table.c:
                continue
            column_type = table.c[key].type
            if isinstance(value, str) and isinstance(column_type, String) and column_type.length:
                value = value[:column_type.length]
            fitted[key] = value
        return fitted

    def _key(self, session, unique, label, public):
        table = self._tables['attributekey']
        if len(unique) > 100:
            unique = unique[:70] + '_' + hashlib.sha256(unique.encode()).hexdigest()[:24]
        label = label[:255]
        existing = session.execute(select(table.c.id).where(table.c.uniqueKey == unique, table.c.displayText == label, table.c.public == public, table.c.deleted_at.is_(None)).order_by(table.c.id)).scalars().first()
        if existing is not None:
            return existing
        return self._insert(session, 'attributekey', uniqueKey=unique, displayText=label, public=public)

    def _write(self, session, payload, identifier=None):
        tables = self._tables
        now = datetime.now()
        category_title = payload['category']
        if len(category_title) > 255:
            category_title = category_title[:220] + ' ' + hashlib.sha256(category_title.encode()).hexdigest()[:24]
        categories = session.execute(select(tables['content']).where(tables['content'].c.type == 'category', tables['content'].c.title == category_title, tables['content'].c.deleted_at.is_(None))).mappings().first()
        category_id = categories['id'] if categories else self._insert(session, 'content', seoUrl='category-' + hashlib.sha256(payload['category'].encode()).hexdigest()[:20], type='category', title=category_title, published=1, created=now)
        content_values = dict(type=payload['kind'], seoUrl=payload['slug'], title=payload.get('name', payload.get('title')), published=1, deleted_at=None, content_category_id=category_id, image_id=None, lastModified=date.fromisoformat(payload['updated']['date']) if payload.get('updated') else now.date())
        if identifier is None:
            identifier = self._insert(session, 'content', **content_values, created=now)
        else:
            # A projected slug can normalize an old malformed seoUrl, and static
            # maps to article. Keep those original routes when editing a page.
            content_values.pop('seoUrl')
            content_values.pop('type')
            self._update(session, 'content', identifier, **content_values)
        previous_created = session.execute(select(func.max(tables['version'].c.created)).where(tables['version'].c.content_id == identifier, tables['version'].c.status == 1)).scalar()
        if previous_created and previous_created >= now:
            now = previous_created + timedelta(microseconds=1)
        body = ''.join('<h2>' + escape(section['title']) + '</h2>' + ''.join('<p>' + escape(paragraph) + '</p>' for paragraph in section['paragraphs']) for section in payload['sections'])
        version_id = self._insert(session, 'version', content_id=identifier, summary=payload['summary'], detail=body, status=1, created=now)
        self._update(session, 'content', identifier, version_id=version_id)
        # Retain private source facts; replace only public facts and our metadata.
        managed_keys = select(tables['attributekey'].c.id).where((tables['attributekey'].c.public == 1) | tables['attributekey'].c.uniqueKey.startswith(_META, autoescape=True))
        session.execute(delete(tables['attribute']).where(tables['attribute'].c.content_id == identifier, tables['attribute'].c.attributekey_id.in_(managed_keys)))
        for index, fact in enumerate(payload.get('facts', payload.get('specifications', []))):
            unique = fact.get('key') or 'fact_' + str(index + 1)
            key_id = self._key(session, unique, fact['label'], 1)
            for value in fact.get('values', [fact.get('value')]):
                self._insert(session, 'attribute', content_id=identifier, attributekey_id=key_id, value=escape(value), published=1, removed=0, flag=0)
        # Owned images are detached from publication; preserve historical rows and
        # shared covers while making this version's image rows canonical.
        session.execute(update(tables['image']).where(tables['image'].c.content_id == identifier).values(published=0))
        assets = []
        if payload['cover']['kind'] != 'monogram':
            assets.append((payload['cover'], None))
        assets += [(image['image'], image.get('caption')) for image in payload.get('images', [])]
        for index, (asset, caption) in enumerate(assets):
            image_id = self._insert(session, 'image', content_id=identifier, title=asset['alt'], caption=caption, remoteUrl=asset.get('src'), fileLocation=asset.get('key'), published=1, created=now)
            if index == 0 and payload['cover']['kind'] != 'monogram':
                self._update(session, 'content', identifier, image_id=image_id)
        session.execute(delete(tables['content_tag']).where(tables['content_tag'].c.content_id == identifier))
        for tag in payload.get('tags', []):
            existing = session.execute(select(tables['tag'].c.id).where(tables['tag'].c.seoUrl == tag['slug'])).scalar()
            if existing is None:
                existing = self._insert(session, 'tag', seoUrl=tag['slug'], title=tag['label'], published=1, created=now)
            self._insert(session, 'content_tag', content_id=identifier, tag_id=existing)
        # The original child rows remain editable by Laravel and represent the
        # API's videos/timeline. A replacement unpublishes former children.
        content = tables['content']
        session.execute(update(content).where(content.c.content_parent_id == identifier, content.c.type.in_(['video', 'timeline'])).values(published=0))
        for field in ('videos', 'timeline'):
            for index, item in enumerate(payload.get(field, [])):
                child = self._insert(session, 'content', type='video' if field == 'videos' else 'timeline', title=item['title'], seoUrl=item.get('youtube_id', f'event-{identifier}-{index}'), timelineDate=date(item['year'], 1, 1) if field == 'timeline' else None, content_parent_id=identifier, published=1, created=now)
                child_version = self._insert(session, 'version', content_id=child, summary=item['description'], detail='<p>' + escape(item['description']) + '</p>', status=1, created=now)
                self._update(session, 'content', child, version_id=child_version)
        from pythoncontent.relational_reads import RelationalReader
        native_rows = RelationalReader(self, session).rows([identifier])
        for field in CONTENT_MODELS[payload['kind']].model_fields:
            if field in {'kind', 'slug', 'schema_version'}:
                continue
            key_id = self._key(session, _META + field, field, 0)
            encoded = json.dumps({'present': field in payload, 'value': payload.get(field), 'native': _digest(self._dependencies(native_rows, identifier, field))}, ensure_ascii=False)
            self._insert(session, 'attribute', content_id=identifier, attributekey_id=key_id, value=encoded, published=1, removed=0, flag=0)
        return identifier

    def import_contents(self, payloads, *, connection=None, skip_existing=False):
        payloads = [validated_document(payload) for payload in payloads]
        with (Session(bind=connection) if connection is not None else self.session_factory()) as session:
            with session.begin():
                self._reflect(session)
                self._serialize_writers(session)
                from pythoncontent.relational_reads import RelationalReader
                identities = set(RelationalReader(self, session).identities)
                count = 0
                for payload in payloads:
                    identity = (payload['kind'], payload['slug'])
                    if identity in identities:
                        if skip_existing:
                            continue
                        raise ContentAlreadyExists(payload['slug'])
                    self._write(session, payload)
                    identities.add(identity)
                    count += 1
        self._invalidate_public_reads()
        return count

    def create_content(self, data):
        payload = validated_document(data)
        self.import_contents([payload])
        return deepcopy(payload)

    def create(self, data):
        return self.create_content(_validated_biography(data))

    def _locked_current(self, session, kind, slug):
        self._reflect(session)
        self._serialize_writers(session)
        from pythoncontent.relational_reads import RelationalReader
        identifier = RelationalReader(self, session).identities.get((kind, slug))
        if identifier is None:
            raise ContentNotFound(slug)
        session.execute(select(self._tables['content'].c.id).where(self._tables['content'].c.id == identifier).with_for_update()).scalar_one()
        # Re-read after locking so external writers cannot stale the ETag check.
        current_id, document = RelationalReader(self, session).get(kind, slug)
        return (current_id, document) if current_id == identifier else (None, None)

    def replace_content(self, kind, slug, data, expected_etag):
        _validate_kind(kind)
        payload = validated_document(data)
        if (payload['kind'], payload['slug']) != (kind, slug):
            raise ValueError('Payload kind and slug must match the requested content')
        with self.session_factory() as session, session.begin():
            identifier, current = self._locked_current(session, kind, slug)
            if current is None:
                raise ContentNotFound(slug)
            if document_etag(current) != expected_etag:
                raise ContentPreconditionFailed(slug)
            self._write(session, payload, identifier)
        self._invalidate_public_reads()
        return deepcopy(payload)

    def replace(self, slug, data, expected_etag):
        return self.replace_content('biography', slug, _validated_biography(data), expected_etag)

    def delete_content(self, kind, slug, expected_etag):
        _validate_kind(kind)
        with self.session_factory() as session, session.begin():
            identifier, current = self._locked_current(session, kind, slug)
            if current is None:
                raise ContentNotFound(slug)
            if document_etag(current) != expected_etag:
                raise ContentPreconditionFailed(slug)
            self._update(session, 'content', identifier, published=0, deleted_at=datetime.now())
        self._invalidate_public_reads()

    def save(self, data):
        payload = validated_document(data)
        with self.session_factory() as session, session.begin():
            self._reflect(session)
            self._serialize_writers(session)
            from pythoncontent.relational_reads import RelationalReader
            identifier = RelationalReader(self, session).identities.get((payload['kind'], payload['slug']))
            self._write(session, payload, identifier)
        self._invalidate_public_reads()
