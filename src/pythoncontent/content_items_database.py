"""Read and edit the existing Biog content_items table without copying content."""
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone
import re
from threading import RLock

from sqlalchemy import MetaData, Table, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from pythoncontent.content_item_codec import encode_content_item, project_content_item
from pythoncontent.content_schema import validated_document
from pythoncontent.content_versions import ContentAlreadyExists, ContentNotFound, ContentPreconditionFailed, document_etag
from pythoncontent.database import MockDatabase, _validate_alias_path, _validate_kind, _validate_tenant_id, _validated_biography
from pythoncontent.legacy_documents import _Body


class ContentItemsDatabase:
    """A site-isolated repository over the native document column and row metadata."""

    backend = 'postgres'

    def __init__(self, session_factory: Callable[[], Session], tenant_id='default', table_prefix=''):
        _validate_tenant_id(tenant_id)
        if not isinstance(table_prefix, str) or (table_prefix and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,49}', table_prefix) is None):
            raise ValueError('Table prefix must be empty or a safe identifier of at most 50 characters')
        self.session_factory = session_factory
        self.tenant_id = tenant_id
        self.table_prefix = table_prefix
        self._schema_state = {'table': None}
        self._reflection_lock = RLock()
        self._request_scope = False
        self._request_projection = None

    def _clone(self, tenant_id):
        view = type(self)(self.session_factory, tenant_id=tenant_id, table_prefix=self.table_prefix)
        view._schema_state = self._schema_state
        view._reflection_lock = self._reflection_lock
        return view

    def for_tenant(self, tenant_id):
        _validate_tenant_id(tenant_id)
        return self if tenant_id == self.tenant_id else self._clone(tenant_id)

    def for_request(self):
        view = self._clone(self.tenant_id)
        view._request_scope = True
        return view

    def _reflect(self, session):
        with self._reflection_lock:
            if self._schema_state['table'] is None:
                self._schema_state['table'] = Table(self.table_prefix + 'content_items', MetaData(), autoload_with=session.connection(), resolve_fks=False)
            return self._schema_state['table']

    def _snapshot(self):
        if self._request_scope and self._request_projection is not None:
            return deepcopy(self._request_projection)
        with self.session_factory() as session:
            table = self._reflect(session)
            rows = session.execute(select(table).where(table.c.is_published.is_(True)).order_by(table.c.id)).mappings()
            result = [project_content_item(row) for row in rows]
        if self._request_scope:
            self._request_projection = result
        return deepcopy(result)

    def ping(self):
        with self.session_factory() as session:
            table = self._reflect(session)
            session.execute(select(table.c.id).limit(1))
        return True

    def list_content(self, kind=None):
        if kind is not None:
            _validate_kind(kind)
        return [document for document in self._snapshot() if kind is None or document['kind'] == kind]

    def link_discovery(self):
        from pythoncontent.link_discovery import LinkDiscovery
        documents, metadata = [], {}
        with self.session_factory() as session:
            table = self._reflect(session)
            rows = session.execute(select(table).where(table.c.is_published.is_(True))).mappings()
            for row in rows:
                document = project_content_item(row)
                documents.append(document)
                raw = row['document']
                metadata[(document['kind'], document['slug'])] = {
                    'linkable': bool(_Body().finish('\n'.join(str(raw.get(field) or '') for field in ('body_html', 'body_html_page_1')))[0]),
                    'published_at': row.get('published_at'), 'updated_at': row.get('updated_at'),
                }
        return LinkDiscovery(documents, metadata=metadata)

    def get_content(self, kind, slug):
        _validate_kind(kind)
        return next((document for document in self.list_content(kind) if document['slug'] == slug), None)

    def get_alias(self, path):
        _validate_alias_path(path)
        for document in self._snapshot():
            kind, slug = document['kind'], document['slug']
            paths = {f'/{slug}', f'/{kind}/{slug}'}
            if kind == 'product':
                paths.add(f'/article/{slug}')
            if path in paths:
                return {'kind': kind, 'slug': slug}
        return None

    def _catalog(self):
        view = MockDatabase(tenant_id=self.tenant_id)
        view.documents = dict(enumerate(self.list_content()))
        return view

    def category_counts(self):
        return self._catalog().category_counts()

    def browse(self, **options):
        return self._catalog().browse(**options)

    def list_content_summaries(self, kind=None, query='', page=1, page_size=20):
        return self._catalog().list_content_summaries(kind, query, page, page_size)

    def get_by_slug(self, slug):
        return self.get_content('biography', slug)

    def list_documents(self):
        return self.list_content('biography')

    @staticmethod
    def _duplicate(error):
        original = error.orig
        return (getattr(original, 'sqlstate', None) == '23505'
                or getattr(original, 'pgcode', None) == '23505'
                or getattr(original, 'sqlite_errorname', '') in {'SQLITE_CONSTRAINT_UNIQUE', 'SQLITE_CONSTRAINT_PRIMARYKEY'})

    @staticmethod
    def _publication_timestamp(payload, current):
        published = payload.get('published') if payload['kind'] == 'article' else None
        # Drivers can return the same instant in the server's local timezone.
        # Editorial dates use UTC, while an unchanged date retains the instant.
        current_utc = current.replace(tzinfo=timezone.utc) if current.tzinfo is None else current.astimezone(timezone.utc)
        if published is None or current_utc.date().isoformat() == published:
            return current
        return datetime.fromisoformat(published).replace(tzinfo=timezone.utc)

    def _replacement_values(self, payload, row):
        published_at = self._publication_timestamp(payload, row['published_at'])
        return dict(document=encode_content_item(payload, existing=row['document'], published_at=published_at),
                    published_at=published_at, updated_at=datetime.now(timezone.utc))

    def _insert(self, session, table, payload):
        now = datetime.now(timezone.utc)
        published_at = self._publication_timestamp(payload, now)
        session.execute(insert(table).values(kind='BIOGRAPHY' if payload['kind'] == 'biography' else 'ARTICLE',
            slug=payload['slug'], document=encode_content_item(payload, published_at=published_at), is_published=True,
            published_at=published_at, created_at=now, updated_at=now))

    def import_contents(self, payloads, connection=None, skip_existing=False):
        payloads = [validated_document(payload) for payload in payloads]
        slug = ''
        try:
            with (Session(bind=connection) if connection is not None else self.session_factory()) as session, session.begin():
                table = self._reflect(session)
                # Unpublished rows still own their globally unique native slug.
                slugs = set(session.execute(select(table.c.slug)).scalars())
                count = 0
                for payload in payloads:
                    slug = payload['slug']
                    if slug in slugs:
                        if skip_existing:
                            continue
                        raise ContentAlreadyExists(slug)
                    self._insert(session, table, payload)
                    slugs.add(slug)
                    count += 1
        except IntegrityError as error:
            if self._duplicate(error):
                raise ContentAlreadyExists(slug) from error
            raise
        self._request_projection = None
        return count

    def create_content(self, data):
        payload = validated_document(data)
        self.import_contents([payload])
        return deepcopy(payload)

    def create(self, data):
        return self.create_content(_validated_biography(data))

    def _locked_current(self, session, kind, slug):
        table = self._reflect(session)
        # The locked row itself supplies the version being checked, including
        # an external editor's committed changes observed after waiting.
        row = session.execute(select(table).where(table.c.slug == slug).with_for_update()).mappings().first()
        if row is None or row['is_published'] is not True:
            raise ContentNotFound(slug)
        current = project_content_item(row)
        if current['kind'] != kind:
            raise ContentNotFound(slug)
        return table, row, current

    def replace_content(self, kind, slug, data, expected_etag):
        _validate_kind(kind)
        payload = validated_document(data)
        if (payload['kind'], payload['slug']) != (kind, slug):
            raise ValueError('Payload kind and slug must match the requested content')
        with self.session_factory() as session, session.begin():
            table, row, current = self._locked_current(session, kind, slug)
            if document_etag(current) != expected_etag:
                raise ContentPreconditionFailed(slug)
            session.execute(update(table).where(table.c.id == row['id']).values(**self._replacement_values(payload, row)))
        self._request_projection = None
        return deepcopy(payload)

    def replace(self, slug, data, expected_etag):
        return self.replace_content('biography', slug, _validated_biography(data), expected_etag)

    def delete_content(self, kind, slug, expected_etag):
        _validate_kind(kind)
        with self.session_factory() as session, session.begin():
            table, row, current = self._locked_current(session, kind, slug)
            if document_etag(current) != expected_etag:
                raise ContentPreconditionFailed(slug)
            # Original ids can be referenced by submitted content and stay intact.
            session.execute(update(table).where(table.c.id == row['id']).values(is_published=False, updated_at=datetime.now(timezone.utc)))
        self._request_projection = None

    def save(self, data):
        payload = validated_document(data)
        try:
            with self.session_factory() as session, session.begin():
                table = self._reflect(session)
                row = session.execute(select(table).where(table.c.slug == payload['slug']).with_for_update()).mappings().first()
                if row is None:
                    self._insert(session, table, payload)
                elif project_content_item(row)['kind'] != payload['kind'] or row['is_published'] is not True:
                    raise ContentAlreadyExists(payload['slug'])
                else:
                    session.execute(update(table).where(table.c.id == row['id']).values(**self._replacement_values(payload, row)))
        except IntegrityError as error:
            if self._duplicate(error):
                raise ContentAlreadyExists(payload['slug']) from error
            raise
        self._request_projection = None
