"""Fresh, bounded-batch projections of relational rows for API operations.

No PublicCatalog or shared cache is constructed here. Legacy identity assignment
needs lightweight headings; document bodies/facts/images are fetched only for the
requested records and their related cards, or in bounded batches for searches.
"""
from itertools import islice
from collections import defaultdict

from sqlalchemy import func, or_, select, true
from sqlalchemy.dialects.postgresql import JSONB

from pythoncontent.database import _summary_page, _validate_summary_options
from pythoncontent.catalog import CatalogPage, card_payload, search_terms, searchable_text
from pythoncontent.legacy_documents import _Body, _clean, _text, canonical_slugs
from pythoncontent.link_discovery import CandidateRequest, LinkDiscovery, ValidationRequest, plain_text

PUBLIC_TYPES = {'biography', 'static', 'article', 'product'}
BATCH_SIZE = 32


def _public(row):
    return row.get('published') in (1, True, '1') and not row.get('deleted_at')


def _kind(row):
    return 'article' if row['type'] == 'static' else row['type']


class RelationalReader:
    def __init__(self, repository, session):
        self.repository, self.session = repository, session
        self.tables = repository._reflect(session)
        content = self.tables['content']
        names = ('id', 'title', 'seoUrl', 'type', 'published', 'deleted_at', 'content_category_id',
                 'uuid', 'seoTitle', 'keywords', 'created', 'hits', 'locked', 'noIndex')
        self.headings = [dict(row) for row in session.execute(
            select(*(content.c[name] for name in names if name in content.c)).order_by(content.c.id)).mappings()]
        self.by_id = {row['id']: row for row in self.headings}
        self.candidates = [row for row in self.headings if _public(row) and row.get('type') in PUBLIC_TYPES]
        self.slugs = canonical_slugs(self.candidates)
        self.identities = {(_kind(row), self.slugs[row['id']]): row['id'] for row in self.candidates}
        self._category_names = {}
        self._category_members = defaultdict(list)
        for row in self.candidates:
            if row['type'] == 'biography':
                self._category_members[self._category(row)].append(row['id'])

    def _fetch(self, name, condition):
        table = self.tables[name]
        if self.session.get_bind().dialect.name == 'postgresql':
            # Match the established aggregate transport exactly. In particular,
            # to_jsonb timestamps use ISO T separators; raw driver datetimes
            # would invalidate existing per-field native dependency digests.
            query = select(func.to_jsonb(table.table_valued(), type_=JSONB)).where(condition).order_by(*table.primary_key.columns)
            return list(self.session.execute(query).scalars())
        return [dict(row) for row in self.session.execute(select(table).where(condition).order_by(*table.primary_key.columns)).mappings()]

    def _category(self, row):
        identifier = row.get('content_category_id')
        if identifier not in self._category_names:
            category = self.by_id.get(identifier, {})
            self._category_names[identifier] = (_text(category.get('title')) if not category.get('deleted_at') else '') or 'Other'
        return self._category_names[identifier]

    def _selection(self, identifiers, related):
        identifiers = set(identifiers)
        if related:
            for identifier in tuple(identifiers):
                target = self.by_id[identifier]
                if _kind(target) != 'biography':
                    continue
                category = self._category(target)
                neighbors = (other for other in self._category_members[category] if other != identifier)
                identifiers.update(islice(neighbors, 3))
        return identifiers

    def rows(self, identifiers, *, related=False):
        identifiers = self._selection(identifiers, related)
        t = self.tables
        content = self._fetch('content', t['content'].c.id.in_(identifiers))
        children = self._fetch('content', t['content'].c.content_parent_id.in_(identifiers))
        attributes = self._fetch('attribute', t['attribute'].c.content_id.in_(identifiers))
        lookup_ids = {row.get('content_category_id') for row in content}
        lookup_ids.update(row.get('link_content_id') for row in attributes)
        # Native category/linked rows must remain exact: presentation-field
        # dependency digests include these complete rows. selected_ids keeps
        # lookup biographies out of document conversion without mutating rows.
        lookup_ids -= identifiers | {row['id'] for row in children} | {None}
        lookups = self._fetch('content', t['content'].c.id.in_(lookup_ids))
        all_ids = identifiers | {row['id'] for row in children}
        covers = {row.get('image_id') for row in content} - {None}
        links = self._fetch('content_tag', t['content_tag'].c.content_id.in_(identifiers))
        return {
            'content': sorted(content + children + lookups, key=lambda row: row['id']),
            'version': self._fetch('version', t['version'].c.content_id.in_(all_ids)),
            'attribute': attributes,
            'attributekey': self._fetch('attributekey', true()),
            'image': self._fetch('image', or_(t['image'].c.content_id.in_(identifiers), t['image'].c.id.in_(covers))),
            'content_tag': links,
            'tag': self._fetch('tag', t['tag'].c.id.in_({row['tag_id'] for row in links})),
        }

    def documents(self, identifiers, *, related=False):
        selected = self._selection(identifiers, related)
        rows = self.rows(selected)
        projected, _ = self.repository._project(rows, canonical=self.slugs, selected_ids=selected)
        wanted = set(identifiers)
        return [(identifier, document) for identifier, document in projected if identifier in wanted], rows

    def get(self, kind, slug):
        identifier = self.identities.get((kind, slug))
        if identifier is None:
            return None, None
        documents, _ = self.documents([identifier], related=True)
        return identifier, documents[0][1] if documents else None

    def batches(self, kind=None, *, related=False):
        identifiers = [row['id'] for row in self.candidates if kind is None or _kind(row) == kind]
        for start in range(0, len(identifiers), BATCH_SIZE):
            yield self.documents(identifiers[start:start + BATCH_SIZE], related=related)

    def browse(self, *, query='', category=None, page=1, page_size=6, sort='name'):
        terms, matches = search_terms(query), []
        for documents, _ in self.batches('biography'):
            for _, document in documents:
                if category is not None and document['category'] != category:
                    continue
                searchable = searchable_text(document)
                if all(term in searchable for term in terms):
                    matches.append(card_payload(document))
        matches.sort(key=lambda item: (item['name'].casefold(), item['slug']), reverse=sort == 'name_desc')
        offset = (page - 1) * page_size
        return CatalogPage(matches[offset:offset + page_size], len(matches), page, page_size)

    def summaries(self, kind=None, query='', page=1, page_size=20):
        _validate_summary_options(kind, query, page, page_size)
        terms, matches = search_terms(query), []
        for (documents, _) in self.batches(kind):
            for _, document in documents:
                summary = {'kind':document['kind'], 'slug':document['slug'],
                           'title':document.get('title', document.get('name', '')),
                           'category':document.get('category', ''), 'summary':document.get('summary', '')}
                searchable = ' '.join(summary.values()).casefold()
                if all(term in searchable for term in terms):
                    matches.append(summary)
        matches.sort(key=lambda item: (item['title'].casefold(), item['kind'], item['slug']))
        offset = (page - 1) * page_size
        return _summary_page(matches[offset:offset + page_size], len(matches), page, page_size)

    def metadata(self, documents, rows):
        native = {row['id']: row for row in rows['content']}
        latest = {}
        for version in rows['version']:
            if version.get('status') in (1, True, '1'):
                old = latest.get(version['content_id'], {})
                if (str(version.get('created') or ''), version['id']) > (str(old.get('created') or ''), old.get('id', 0)):
                    latest[version['content_id']] = version
        metadata, editorial = {}, []
        for identifier, document in documents:
            row, version = native[identifier], latest.get(identifier, {})
            linkable = bool(_Body().finish(version.get('detail') or version.get('markdown'))[0])
            metadata[(document['kind'], document['slug'])] = {
                'aliases':[str(row.get('uuid') or '').replace('_', ' '), row.get('seoTitle') or ''],
                'keywords':[word.strip() for word in plain_text(row.get('keywords')).split(',') if word.strip()],
                'published_at':row.get('created'), 'linkable':linkable,
            }
            editorial.append({'kind':document['kind'], 'slug':document['slug'],
                              'title':document.get('title', document.get('name', '')),
                              'hits':row.get('hits'), 'locked':row.get('locked'), 'no_index':row.get('noIndex'),
                              'updated_at':document.get('updated', {}).get('date'),
                              'approved_at':version.get('created'), 'linkable':linkable})
        return metadata, editorial

    def aliases(self, documents):
        wanted = {identifier for identifier, _ in documents}
        aliases = []
        for row in self.candidates:
            if row['id'] not in wanted or not row.get('seoUrl'):
                continue
            kind, old = _kind(row), _clean(row['seoUrl'])
            if not old:
                continue
            paths = (f'/biography/{old}', f'/{old}') if kind == 'biography' else (f'/{old}', f'/{row["type"]}/{old}')
            aliases.extend({'kind':kind,'slug':self.slugs[row['id']],'path':path} for path in paths)
        return aliases


class RelationalDiscovery:
    """Score bounded batches; keep only the requested top results."""
    def __init__(self, repository):
        self.repository = repository

    def candidates(self, queries, *, types=('biography', 'article'), source=None, limit=10, origin=''):
        request = CandidateRequest(queries=queries, types=list(types), source=source, limit=limit)
        best = []
        with self.repository._read_session() as session:
            reader = RelationalReader(self.repository, session)
            for documents, rows in reader.batches():
                metadata, _ = reader.metadata(documents, rows)
                discovery = LinkDiscovery([doc for _, doc in documents], aliases=reader.aliases(documents), metadata=metadata)
                best.extend(discovery._ranked_candidates(**request.model_dump(), origin=origin))
                best.sort(key=lambda pair:pair[0])
                del best[limit:]
        results = [result for _, result in best]
        represented = {query for result in results for query in result['matched_queries']}
        return {'count':len(results), 'results':results,
                'unmatched_queries':[query for query in request.queries if query not in represented]}

    def validate(self, targets, *, source=None, origin=''):
        request = ValidationRequest(targets=targets, source=source)
        documents, metadata = [], {}
        with self.repository._read_session() as session:
            reader = RelationalReader(self.repository, session)
            identifiers = [reader.identities[(target.kind, target.slug)] for target in request.targets
                           if (target.kind, target.slug) in reader.identities]
            if identifiers:
                documents, rows = reader.documents(set(identifiers))
                metadata, _ = reader.metadata(documents, rows)
        return LinkDiscovery([doc for _, doc in documents], metadata=metadata).validate(**request.model_dump(), origin=origin)
