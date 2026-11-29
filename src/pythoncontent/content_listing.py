"""Public article discovery using the request's existing content repository."""

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from pythoncontent.catalog import CatalogPage, PAGE_SIZE, pagination_numbers, search_terms
from pythoncontent.rendering import templates

router = APIRouter()


def article_records(database) -> list[dict]:
    records = database.list_content('article')
    records.sort(key=lambda item: (item['title'].casefold(), item['slug']))
    records.sort(key=lambda item: item.get('published') or '', reverse=True)
    return records


def article_previews(database) -> list[dict]:
    return article_records(database)[:3]


def article_search_text(article: dict) -> str:
    values = [article.get(key) or '' for key in ('title', 'category', 'summary', 'intro', 'author')]
    values.extend(tag['label'] for tag in article.get('tags', []))
    for section in article.get('sections', []):
        values.extend([section['title'], *section['paragraphs']])
    return ' '.join(values).casefold()


@router.get('/articles', response_class=HTMLResponse, include_in_schema=False)
def article_index(request: Request, q: str = Query(default='', max_length=200),
                  page: int = Query(default=1, ge=1, le=100000)):
    query = q.strip()
    terms = search_terms(query)
    records = article_records(request.state.database)
    if terms:
        records = [article for article in records if all(term in article_search_text(article) for term in terms)]
    offset = (page - 1) * PAGE_SIZE
    results = CatalogPage(records[offset:offset + PAGE_SIZE], len(records), page, PAGE_SIZE)
    if page > results.pages:
        return templates.TemplateResponse(request=request, name='catalog_not_found.html', status_code=404,
                                          context={'title': 'Page not found', 'collection_name': 'article',
                                                   'collection_plural': 'articles',
                                                   'collection_route': 'article_index'})
    return templates.TemplateResponse(request=request, name='content_listing.html', context={
        'articles': results.items, 'query': query, 'results': results,
        'page_numbers': pagination_numbers(results),
    })
