from copy import deepcopy
from urllib.parse import urlsplit

import pytest

from pythoncontent.catalog import category_slug
from pythoncontent.mock_data import sample_documents, sample_type_documents
from pythoncontent.page_cache import CachedPage, PageCache
from pythoncontent.page_dependencies import affected_page, content_dependencies


def cache_key(url, tenant='default', host=b'example.test'):
    parts = urlsplit(url)
    return tenant, 'https:biog:v1', host, parts.path.encode(), parts.query.encode()


@pytest.fixture
def biography():
    return next(document for document in sample_documents().values() if document['slug'] == 'elon-musk')


def test_targeted_invalidation_preserves_unrelated_urls_and_tenants(biography):
    cache = PageCache()
    paths = ['/biography/elon-musk', '/biography/elon-musk/images', '/search?q=Elon',
             '/search?q=Stevie', '/category/music', '/categories', '/about', '/contact']
    for tenant in ('default', 'other'):
        for path in paths:
            key = cache_key(path, tenant)
            cache.store(key, CachedPage(200, (), b'page'), cache.lookup(key)[1])
    previous_generation = cache.lookup(cache_key('/biography/elon-musk'))[1]
    updated = deepcopy(biography)
    updated['intro'] = 'Updated introduction'
    cache.invalidate_content('default', biography, updated)
    for path in paths[:3]:
        assert cache.lookup(cache_key(path))[0] is None
    for path in paths[3:]:
        assert cache.lookup(cache_key(path))[0] is not None
    for path in paths:
        assert cache.lookup(cache_key(path, 'other'))[0] is not None
    assert not cache.store(cache_key('/biography/elon-musk'), CachedPage(200, (), b'old'), previous_generation)


def test_render_dependencies_include_related_cards_but_not_plain_tags(biography):
    dependencies = content_dependencies({'story': biography, 'tags':[{'slug':'innovation','label':'Innovation'}]})
    assert ('biography', 'elon-musk') in dependencies
    assert ('biography', biography['related'][0]['slug']) in dependencies
    assert ('biography', 'innovation') not in dependencies
    assert affected_page(cache_key('/biography/unrelated-owner'), dependencies, biography, biography)


def test_search_new_match_is_invalidated_even_if_edited_content_was_not_displayed(biography):
    updated = deepcopy(biography)
    updated['intro'] += ' unique-new-keyword'
    assert affected_page(cache_key('/search?q=unique-new-keyword'), frozenset(), biography, updated)
    assert not affected_page(cache_key('/search?q=absent-keyword'), frozenset(), biography, updated)
    assert not affected_page(cache_key('/search'), frozenset(), biography, updated)


def test_category_move_invalidates_old_new_membership_and_filter_counts(biography):
    updated = deepcopy(biography)
    updated['category'] = 'Science'
    for path in ['/category/business', '/category/science', '/categories', '/search?q=Stevie']:
        assert affected_page(cache_key(path), frozenset(), biography, updated), path
    assert not affected_page(cache_key('/biography/stevie-wonder'), frozenset(), biography, updated)


def test_tag_and_fact_changes_invalidate_old_and_new_collections(biography):
    updated = deepcopy(biography)
    updated['tags'] = [{'slug':'new-tag','label':'New tag'}]
    fact = next(fact for fact in updated['facts'] if fact.get('key') == 'occupations')
    old_value = fact.get('value') or fact['values'][0]
    fact.pop('value', None)
    fact['values'] = ['Astronaut']
    for path in ['/tags', '/tag/innovation', '/tag/new-tag',
                 '/bio/occupations/' + category_slug(old_value), '/bio/occupations/astronaut']:
        assert affected_page(cache_key(path), frozenset(), biography, updated), path
    assert not affected_page(cache_key('/tag/music'), frozenset(), biography, updated)


@pytest.mark.parametrize('created', [False, True])
def test_creation_and_deletion_update_membership_without_flushing_static_pages(biography, created):
    before, after = (None, biography) if created else (biography, None)
    for path in ['/', '/biography', '/categories', '/tags', '/search?q=Elon']:
        assert affected_page(cache_key(path), frozenset(), before, after), path
    for path in ['/about', '/contact', '/biography/stevie-wonder']:
        assert not affected_page(cache_key(path), frozenset(), before, after), path


def test_article_policy_aliases_and_articles_are_separate_from_biographies():
    article = deepcopy(next(document for document in sample_type_documents().values() if document['kind'] == 'article'))
    article['slug'] = 'terms-of-use'
    for path in ['/article/terms-of-use', '/static/terms-of-use', '/articles']:
        assert affected_page(cache_key(path), frozenset(), article, article), path
    for path in ['/biography', '/search?q=Elon', '/categories', '/static/privacy-policy']:
        assert not affected_page(cache_key(path), frozenset(), article, article), path


def test_new_category_peer_invalidates_dynamically_selected_related_cards(biography):
    from pythoncontent.page_dependencies import rendering_dependencies
    dependencies = rendering_dependencies({'story': biography})
    peer = deepcopy(biography)
    peer['slug'] = 'new-business-peer'
    assert affected_page(cache_key('/biography/elon-musk'), dependencies, None, peer)
    peer['category'] = 'Music'
    assert not affected_page(cache_key('/biography/elon-musk'), dependencies, None, peer)
