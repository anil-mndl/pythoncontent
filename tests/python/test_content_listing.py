"""Articles remain discoverable through each site's public theme."""

from copy import deepcopy
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from pythoncontent.database import MockDatabase
from pythoncontent.main import create_app
from pythoncontent.mock_data import sample_documents, sample_type_documents
from pythoncontent.tenancy import TenantRegistry


def articles(count=8):
    seed = next(item for item in sample_type_documents().values() if item['kind'] == 'article')
    items = {}
    for number in range(count):
        article = deepcopy(seed)
        article.update(slug=f'article-{number:02}', title=f'Article {number:02}',
                       summary=f'A useful perspective {number:02}.', related=[])
        items[uuid4()] = article
    return items


@pytest.fixture(params=['editorial', 'modern'])
def site(request):
    tenants = TenantRegistry.from_json(json.dumps([{
        'id': 'default', 'name': 'Article collection', 'domains': ['testserver'], 'theme': request.param,
    }]))
    app = create_app(tenants=tenants, environ={'PYTHONCONTENT_DATABASE_BACKEND': 'mock'})
    records = {**sample_documents(), **sample_type_documents(), **articles()}
    app.state.database = MockDatabase(documents=records)
    with TestClient(app) as client:
        yield client, app, request.param


def test_article_listing_has_native_detail_links_and_excludes_other_kinds(site):
    client, _, theme = site
    response = client.get('/articles')
    assert response.status_code == 200
    assert f'data-theme="{theme}"' in response.text
    assert response.text.count('data-article=') == 6
    assert '/article/article-00' in response.text
    assert 'data-biography=' not in response.text
    assert '/product/' not in response.text
    assert 'aria-label="Pagination"' in response.text
    assert 'role="search"' in response.text


def test_home_previews_three_articles_and_navigation_opens_listing(site):
    client, _, _ = site
    response = client.get('/')
    assert response.status_code == 200
    assert response.text.count('data-article=') == 3
    assert 'Latest articles' in response.text
    assert '/article/article-00' in response.text
    assert '/article/article-03' not in response.text
    assert '/articles' in response.text
    assert 'View all articles' in response.text
    assert '>Articles</a>' in client.get('/about').text


def test_search_is_case_insensitive_matches_all_words_and_preserves_query_in_pagination(site):
    client, _, _ = site
    first = client.get('/articles', params={'q': '  PERSPECTIVE article  '})
    assert first.status_code == 200
    assert first.text.count('data-article=') == 6
    assert 'page=2' in first.text
    assert 'q=' in first.text and 'PERSPECTIVE' in first.text
    second = client.get('/articles', params={'q': 'PERSPECTIVE article', 'page': 2})
    assert second.status_code == 200
    assert second.text.count('data-article=') == 2
    assert '/article/article-06' in second.text
    assert '/article/article-00' not in second.text
    assert 'Showing 7–8 of 8' in second.text


def test_empty_search_is_safe_and_page_bounds_are_explicit(site):
    client, _, _ = site
    query = '<script>alert(1)</script>'
    response = client.get('/articles', params={'q': query})
    assert response.status_code == 200
    assert 'No articles found' in response.text
    assert query not in response.text and '&lt;script&gt;' in response.text
    assert 'No articles found' in client.get('/articles?q=%25').text
    missing = client.get('/articles?q=Article&page=10')
    assert missing.status_code == 404 and 'Page not found' in missing.text
    assert 'Explore all articles' in missing.text
    assert 'Explore all biographies' not in missing.text
    assert client.get('/articles?page=0').status_code == 422
    assert client.get('/articles?page=invalid').status_code == 422


def test_empty_article_collection_keeps_home_and_listing_available(site):
    client, app, _ = site
    app.state.database = MockDatabase(documents=sample_documents())
    homepage = client.get('/')
    assert homepage.status_code == 200
    assert 'Latest articles' not in homepage.text
    response = client.get('/articles')
    assert response.status_code == 200 and 'No articles found' in response.text
    assert client.get('/articles?page=2').status_code == 404


def test_private_cover_keys_stay_behind_parent_image_route(site):
    client, app, _ = site
    records = articles(1)
    next(iter(records.values()))['cover'] = {
        'kind': 's3', 'key': 'private/articles/photo.jpg', 'alt': 'Article cover',
    }
    app.state.database = MockDatabase(documents=records)
    response = client.get('/articles')
    assert response.status_code == 200
    assert '/media/content/article/article-00/cover?variant=card' in response.text
    assert 'private/articles/photo.jpg' not in response.text
    assert 'alt="Article cover"' in response.text
