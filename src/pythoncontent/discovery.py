"""Public discovery views over the current mock document collection."""

from pythoncontent.catalog import CatalogPage, PAGE_SIZE, SortOrder, card_payload, category_slug


def topic_counts(documents: list[dict]) -> list[dict]:
    topics = {}
    for document in documents:
        for tag in document['tags']:
            item = topics.setdefault(tag['slug'], {**tag, 'count':0})
            item['count'] += 1
    return sorted(topics.values(), key=lambda item:(item['label'].casefold(),item['slug']))


def fact_values(document: dict, key: str):
    for fact in document['facts']:
        if fact.get('key') == key:
            for value in fact.get('values', [fact.get('value')]):
                yield fact['label'], value


def collection_page(documents: list[dict], page: int, sort: SortOrder) -> CatalogPage:
    ordered = sorted(documents, key=lambda data:(data['name'].casefold(),data['slug']), reverse=sort=='name_desc')
    offset = (page-1)*PAGE_SIZE
    return CatalogPage([card_payload(data) for data in ordered[offset:offset+PAGE_SIZE]],len(ordered),page,PAGE_SIZE)


def fact_matches(document: dict, key: str, slug: str) -> bool:
    return any(category_slug(value)==slug for _,value in fact_values(document,key))
