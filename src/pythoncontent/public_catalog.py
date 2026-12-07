"""Prepared public catalog over validated relational data; no database indexes."""

from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime, timezone

from pythoncontent.catalog import CatalogPage, CategoryCount, card_payload, category_slug, searchable_text, search_terms
from pythoncontent.database import _summary_page, _validate_summary_options
from pythoncontent.editorial_queue import EditorialQueue, _hits
from pythoncontent.legacy_urls import FactAliases

# Home page section sizes. Each person appears in at most one section.
HOME_POPULAR = 8
HOME_FEATURED_POOL = 40
HOME_SPOTLIGHT = 3
HOME_UPDATED = 6
HOME_FIELDS = 3
HOME_FIELD_PICKS = 4
HOME_RECENT = 18
# The legacy catch-all bucket is not a field worth featuring.
_UNFEATURED_CATEGORIES = frozenset({'Other'})


class PublicCatalog:
    """Own one projection internally; copy only records returned to callers."""

    def __init__(self, projection, *, category_aliases=(), discovery_metadata=None,
                 editorial_records=(), popularity_available=False):
        documents, aliases = projection
        self._documents = [document for _, document in documents]
        self._identities = {(document['kind'], document['slug']): document for document in self._documents}
        self._aliases = {alias['path']: {'kind':alias['kind'], 'slug':alias['slug']} for alias in aliases}
        self._biographies = [document for document in self._documents if document['kind'] == 'biography']
        self._recent = tuple(reversed(self._biographies))
        self._ordered = sorted(self._biographies, key=lambda document:(document['name'].casefold(), document['slug']))
        self._cards = {document['slug']:card_payload(document) for document in self._biographies}
        self._search = {document['slug']:searchable_text(document) for document in self._biographies}
        self._categories = sorted(Counter(document['category'] for document in self._biographies).items(), key=lambda item:item[0].casefold())
        category_names = {name for name, _ in self._categories}
        category_targets = defaultdict(set)
        for alias, name in category_aliases:
            if alias and name in category_names:
                category_targets[alias].add(category_slug(name))
        self._category_aliases = {alias: next(iter(targets)) for alias, targets in category_targets.items()
                                 if len(targets) == 1}
        self._fact_aliases = FactAliases(
            (fact['key'], value) for document in self._biographies for fact in document['facts']
            if fact.get('key') for value in fact.get('values', [fact.get('value')]))
        self._summaries = sorted(({
            'kind':document['kind'], 'slug':document['slug'],
            'title':document.get('title', document.get('name', '')),
            'category':document.get('category', ''), 'summary':document.get('summary', ''),
        } for document in self._documents), key=lambda item:(item['title'].casefold(), item['kind'], item['slug']))
        self._summary_search = [' '.join(item.values()).casefold() for item in self._summaries]
        self._discovery_metadata = discovery_metadata or {}
        self._editorial_queue = EditorialQueue(editorial_records, popularity_available=popularity_available)
        hits = {}
        if popularity_available:
            for record in editorial_records:
                value = _hits(record.get('hits')) if record.get('kind') == 'biography' else None
                if value:
                    hits[record.get('slug')] = value
        self._popular = tuple(sorted((document for document in self._biographies if document['slug'] in hits),
                                     key=lambda document: (-hits[document['slug']], document['name'].casefold(), document['slug'])))
        # Stable sort: people updated on the same day stay newest-added first.
        self._updated = tuple(sorted((document for document in self._recent if document.get('updated')),
                                     key=lambda document: document['updated']['date'], reverse=True))

    def editorial_queue(self):
        return self._editorial_queue

    def link_discovery(self):
        # This derivative belongs to the current request. Retaining its index
        # would grow the catalog after its owned graph has been accounted.
        from pythoncontent.link_discovery import LinkDiscovery
        aliases = [dict(target, path=path) for path, target in self._aliases.items()]
        return LinkDiscovery(self._documents, aliases=aliases, metadata=self._discovery_metadata)

    def list_content(self, kind=None):
        return deepcopy([document for document in self._documents if kind is None or document['kind'] == kind])

    def get_content(self, kind, slug):
        return deepcopy(self._identities.get((kind, slug)))

    def get_alias(self, path):
        return deepcopy(self._aliases.get(path))

    def category_counts(self):
        return [CategoryCount(name, count) for name, count in self._categories]

    def get_category_alias(self, slug):
        return self._category_aliases.get(slug)

    def get_fact_alias(self, key, value):
        return self._fact_aliases.get(key, value)

    def browse(self, *, query='', category=None, page=1, page_size=6, sort='name'):
        terms = search_terms(query)
        documents = reversed(self._ordered) if sort == 'name_desc' else self._ordered
        matches = [document['slug'] for document in documents
                   if (category is None or document['category'] == category)
                   and all(term in self._search[document['slug']] for term in terms)]
        offset = (page - 1) * page_size
        return CatalogPage(deepcopy([self._cards[slug] for slug in matches[offset:offset + page_size]]), len(matches), page, page_size)

    def browse_recent(self, *, page_size=20):
        return CatalogPage(deepcopy([self._cards[document['slug']] for document in self._recent[:page_size]]),
                           len(self._biographies), 1, page_size)

    def home_sections(self, *, today=None):
        """Cards for each home page section; no person is repeated across sections.

        Popularity is the imported legacy hit count. The featured biography
        rotates daily through well-read people with a photo, below the
        most-popular list so the two never overlap.
        """
        today = today or datetime.now(timezone.utc).date()
        shown = set()

        def take(documents, limit):
            picked = []
            for document in documents:
                if len(picked) == limit:
                    break
                if document['slug'] not in shown:
                    shown.add(document['slug'])
                    picked.append(document)
            return picked

        def card(document, **extra):
            return dict(deepcopy(self._cards[document['slug']]), **deepcopy(extra))

        ranking = self._popular or self._recent
        popular = take(self._popular, HOME_POPULAR)
        candidates = [document for document in ranking if document['slug'] not in shown]
        pool = ([document for document in candidates if document['cover']['kind'] in ('image', 's3')]
                or candidates)[:HOME_FEATURED_POOL]
        start = today.toordinal() % len(pool) if pool else 0
        lead = take(pool[start:] + pool[:start], 1 + HOME_SPOTLIGHT)
        updated = take(self._updated, HOME_UPDATED)
        fields = []
        top_categories = sorted((item for item in self._categories if item[0] not in _UNFEATURED_CATEGORIES),
                                key=lambda item: (-item[1], item[0].casefold()))
        for name, count in top_categories[:HOME_FIELDS]:
            picks = take((document for document in ranking if document['category'] == name), HOME_FIELD_PICKS)
            if picks:
                fields.append({'name': name, 'slug': category_slug(name), 'count': count,
                               'people': [card(document) for document in picks]})
        recent = take(self._recent, HOME_RECENT)
        return {
            'featured': card(lead[0], updated=lead[0].get('updated'), reading_minutes=lead[0].get('reading_minutes'))
                        if lead else None,
            'spotlight': [card(document) for document in lead[1:]],
            'popular': [card(document) for document in popular],
            'updated': [card(document, updated=document['updated']) for document in updated],
            'fields': fields,
            'recent': [card(document) for document in recent],
        }

    def list_content_summaries(self, kind=None, query='', page=1, page_size=20):
        _validate_summary_options(kind, query, page, page_size)
        terms = search_terms(query)
        matches = [item for item, text in zip(self._summaries, self._summary_search, strict=True)
                   if (kind is None or item['kind'] == kind) and all(term in text for term in terms)]
        offset = (page - 1) * page_size
        return _summary_page(deepcopy(matches[offset:offset + page_size]), len(matches), page, page_size)
