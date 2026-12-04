"""Prepared public catalog over validated relational data; no database indexes."""

from collections import Counter, defaultdict
from copy import deepcopy

from pythoncontent.catalog import CatalogPage, CategoryCount, card_payload, category_slug, searchable_text, search_terms
from pythoncontent.database import _summary_page, _validate_summary_options
from pythoncontent.editorial_queue import EditorialQueue
from pythoncontent.legacy_urls import FactAliases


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
        self._link_discovery = None
        self._editorial_queue = EditorialQueue(editorial_records, popularity_available=popularity_available)

    def editorial_queue(self):
        return self._editorial_queue

    def link_discovery(self):
        if self._link_discovery is None:
            from pythoncontent.link_discovery import LinkDiscovery
            aliases = [dict(target, path=path) for path, target in self._aliases.items()]
            self._link_discovery = LinkDiscovery(self._documents, aliases=aliases, metadata=self._discovery_metadata)
        return self._link_discovery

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

    def list_content_summaries(self, kind=None, query='', page=1, page_size=20):
        _validate_summary_options(kind, query, page, page_size)
        terms = search_terms(query)
        matches = [item for item, text in zip(self._summaries, self._summary_search, strict=True)
                   if (kind is None or item['kind'] == kind) and all(term in text for term in terms)]
        offset = (page - 1) * page_size
        return _summary_page(deepcopy(matches[offset:offset + page_size]), len(matches), page, page_size)
