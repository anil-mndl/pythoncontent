"""Content dependencies and collection membership for targeted HTML invalidation."""

from urllib.parse import parse_qs, unquote

from pythoncontent.catalog import category_slug, searchable_text, search_terms
from pythoncontent.discovery import fact_matches


def content_dependencies(value) -> frozenset[tuple[str, str]]:
    dependencies = set()
    if isinstance(value, dict):
        if isinstance(value.get('slug'), str):
            kind = value.get('kind') or ('biography' if 'name' in value else None)
            if kind in {'biography', 'article', 'product'}:
                dependencies.add((kind, value['slug']))
        for item in value.values():
            if isinstance(item, (dict, list, tuple)):
                dependencies.update(content_dependencies(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            dependencies.update(content_dependencies(item))
    return frozenset(dependencies)


def rendering_dependencies(context) -> frozenset[tuple[str, str]]:
    dependencies = content_dependencies(context)
    story = context.get('story', {})
    if story.get('kind') == 'biography' and 'related' in story:
        # The relational repository derives related cards from category peers.
        # A new peer may affect the page without appearing in its current cards.
        dependencies |= {('related-category', story['category'])}
    return dependencies


def affected_page(key, dependencies, before: dict | None, after: dict | None) -> bool:
    """Match old AND new membership, including previously empty search results."""
    documents = [document for document in (before, after) if document is not None]
    path = unquote(key[3].decode('utf-8', errors='replace'))
    parameters = parse_qs(key[4].decode('utf-8', errors='replace'), keep_blank_values=True)
    query = parameters.get('q', [''])[-1]
    category = parameters.get('category', [''])[-1]
    category_changed = (any(document['kind'] == 'biography' for document in documents)
                        and (before is None or after is None or before.get('category') != after.get('category')))
    # Catalog filters display category counts, even when this content does not
    # match the selected query. Ordinary text edits do not change those counts.
    if category_changed and (path in {'/', '/biography', '/search', '/categories'} or path.startswith('/category/')):
        return True
    if category_changed and any(('related-category', document['category']) in dependencies for document in documents):
        return True
    for document in documents:
        kind, slug = document['kind'], document['slug']
        if (kind, slug) in dependencies:
            return True
        root = f'/{kind}/{slug}'
        if path == root or path.startswith(root + '/'):
            return True
        if kind == 'article':
            if path == '/static/' + slug and slug in {'terms-of-use', 'privacy-policy'}:
                return True
            if path == '/':
                return True
            if path == '/articles':
                from pythoncontent.content_listing import article_search_text
                if all(term in article_search_text(document) for term in search_terms(query)):
                    return True
        if kind != 'biography':
            continue
        if path in {'/', '/biography'}:
            return True
        if path == '/search' and (query.strip() or category):
            if (not category or category == document['category']) and all(
                    term in searchable_text(document) for term in search_terms(query)):
                return True
        if path == '/category/' + category_slug(document['category']):
            return True
        if path.startswith('/tag/') and any('/tag/' + tag['slug'] == path for tag in document.get('tags', [])):
            return True
        if path.startswith('/bio/'):
            parts = path.split('/')
            if len(parts) == 4 and fact_matches(document, parts[2], parts[3]):
                return True
        if path.startswith('/video/') and any('/video/' + video['youtube_id'] == path for video in document.get('videos', [])):
            return True
        if path == '/static/coronavirus' and any(tag['slug'].startswith('coronavirus-status-') for tag in document.get('tags', [])):
            return True
    biographies = [document for document in documents if document['kind'] == 'biography']
    if biographies:
        if path == '/categories':
            return before is None or after is None or before.get('category') != after.get('category')
        if path == '/tags':
            return (before or {}).get('tags', []) != (after or {}).get('tags', [])
    return False
