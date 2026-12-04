from copy import deepcopy

import pytest

from pythoncontent.content_schema import validated_document
from pythoncontent.mock_data import BIOGRAPHIES
from test_content_type_schema import typed_document


def document(kind, slug, title, body='A published body.', **fields):
    data = deepcopy(BIOGRAPHIES[0]) if kind == 'biography' else typed_document(kind, slug)
    data.update(slug=slug, category='Business', summary='A summary.',
                intro='Introduction.', sections=[{'id': 'story', 'title': 'Story', 'paragraphs': [body]}],
                seo={'title': title, 'description': 'Description.'}, tags=[])
    data.update(fields)
    data['name' if kind == 'biography' else 'title'] = title
    return validated_document(data)


def index(documents, **kwargs):
    from pythoncontent.link_discovery import LinkDiscovery
    return LinkDiscovery(documents, **kwargs)


def test_queries_find_variations_across_types_rank_and_deduplicate():
    bio = document('biography', 'warren-buffett', 'Warren Edward Buffett',
                   facts=[{'key': 'also_known_as', 'label': 'Also known as', 'value': 'Oracle of Omaha'}])
    body = document('article', 'omaha-investor', 'An investment story', 'Warren Buffett worked in Omaha.')
    service = index([body, bio])
    result = service.candidates(['Warren Buffett', 'Oracle of Omaha', 'No such person'])
    assert result['count'] == 2
    assert [(r['kind'], r['slug']) for r in result['results']] == [('biography', 'warren-buffett'), ('article', 'omaha-investor')]
    top = result['results'][0]
    assert top['matched_queries'] == ['Warren Buffett', 'Oracle of Omaha']
    assert 'alias' in top['matched_on']
    assert top['path'] == '/biography/warren-buffett' and top['suggested_anchor'] == 'Warren Edward Buffett'
    assert result['unmatched_queries'] == ['No such person']
    assert 'body' not in top and 'score' not in top


def test_exact_titles_outrank_newer_body_mentions_and_limits_are_global():
    exact = document('article', 'exact', 'Patient Capital', published='2000-01-01')
    references = [document('article', f'ref-{i}', f'Latest {i}', 'Patient Capital is mentioned.', published='2026-01-01') for i in range(110)]
    result = index(references + [exact]).candidates(['Patient Capital'], limit=1)
    assert result['results'][0]['slug'] == 'exact'
    # A query may match the corpus yet be absent from a limited response.
    result = index([exact, document('article', 'different', 'Different', published='1990-01-01')]).candidates(['Patient Capital', 'Different'], limit=1)
    assert result['unmatched_queries'] == ['Different']


def test_normalization_reordered_tokens_and_contextual_bounded_snippets():
    body = 'Préface. ' * 120 + '<p>Beyonc&#xE9; explores sustainable finance.</p>'
    result = index([document('article', 'unicode', 'A story', body)]).candidates(['FINANCE Beyoncé'])
    candidate = result['results'][0]
    assert candidate['matched_on'] == ['body']
    assert 'Beyoncé' in candidate['snippet'] and len(candidate['snippet']) <= 300
    assert '<p>' not in candidate['snippet']
    normalized = index([document('article', 'normalized', '  Élan\t &amp;  Research  ')]).candidates(['élan & research'])
    assert normalized['results'][0]['matched_on'][0] == 'title'


def test_literal_percent_and_underscore_do_not_become_wildcards_or_token_queries():
    service = index([document('article', 'literal', '50%_signal'), document('article', 'other', '50 percent signal')])
    assert [r['slug'] for r in service.candidates(['50%_signal'])['results']] == ['literal']
    assert service.candidates(['missing']) == {'count': 0, 'results': [], 'unmatched_queries': ['missing']}


def test_public_body_visibility_self_exclusion_and_product_opt_in():
    empty = document('article', 'empty', 'Target', '<script>secret</script><style>hidden</style><p> </p>')
    source = document('biography', 'source', 'Target')
    product = document('product', 'product', 'Target')
    hidden_body = document('article', 'script-only', 'Unrelated story', '<script>needle</script><p>Real body.</p>')
    service = index([empty, source, product, hidden_body])
    assert service.candidates(['Target'], source={'kind': 'biography', 'slug': 'source'})['count'] == 0
    assert service.candidates(['Target'], types=['product'])['results'][0]['kind'] == 'product'
    assert service.candidates(['needle'])['count'] == 0
    assert service.validate([{'kind': 'article', 'slug': 'empty'}])['results'][0]['reason'] == 'not_linkable'


def test_existing_aliases_native_keywords_tickers_and_dates_are_searchable():
    doc = document('article', 'chip-maker', 'A semiconductor business')
    service = index([doc], aliases=[{'path': '/article/nvidia-history', 'kind': 'article', 'slug': doc['slug']}],
                    metadata={('article', doc['slug']): {'aliases': ['NVIDIA Corporation'], 'tickers': ['NVDA'],
                               'keywords': ['graphics processors'], 'published_at': '2020-01-01', 'updated_at': '2026-01-01'}})
    for query, field in [('NVDA', 'ticker'), ('nvidia history', 'alias'), ('graphics processors', 'keywords')]:
        candidate = service.candidates([query])['results'][0]
        assert field in candidate['matched_on']
        assert candidate['published_at'] == '2020-01-01' and candidate['updated_at'] == '2026-01-01'
    assert service.candidates(['NVDA', 'NVDA'])['results'][0]['matched_queries'] == ['NVDA']


def test_validate_reports_canonical_urls_missing_self_and_changes_without_fetching():
    service = index([document('article', 'live', 'Live')])
    targets = [{'kind': 'article', 'slug': 'live', 'url': 'https://other.example/old'},
               {'kind': 'biography', 'slug': 'missing'}]
    result = service.validate(targets, origin='https://alpha.test')
    assert result['all_valid'] is False
    assert result['results'][0] == {'kind': 'article', 'slug': 'live', 'valid': True,
                                  'url': 'https://alpha.test/article/live', 'path': '/article/live', 'url_changed': True}
    assert result['results'][1] == {'kind': 'biography', 'slug': 'missing', 'valid': False, 'reason': 'not_found'}
    assert service.validate([targets[0]], source={'kind': 'article', 'slug': 'live'})['results'][0]['reason'] == 'self_link'
    assert service.validate([]) == {'all_valid': True, 'results': []}
    assert service.validate([{'kind': 'article', 'slug': 'live', 'url': '/article/live'}])['results'][0]['url_changed'] is False


def test_results_are_independent_and_do_not_mutate_source_documents():
    original = document('article', 'live', 'Live')
    service = index([original])
    result = service.candidates(['Live'])
    result['results'][0]['keywords'].append('Corrupted')
    result['results'][0]['categories'].append('Corrupted')
    assert service.candidates(['Live'])['results'][0]['categories'] == ['Business']
    assert 'Corrupted' not in repr(original)


def test_mock_repository_preserves_registered_legacy_aliases():
    from pythoncontent.database import MockDatabase
    repository = MockDatabase()
    repository.save(document('article', 'modern-name', 'A new title'))
    repository.save_alias('/article/familiar-old-name', 'article', 'modern-name')
    assert repository.link_discovery().candidates(['familiar old name'])['results'][0]['slug'] == 'modern-name'


def test_query_tokens_can_span_keyword_entries_and_intro_snippet_is_relevant():
    doc = document('article', 'chips', 'Chip industry', intro='Introduction about foundries.')
    service = index([doc], metadata={('article', 'chips'): {'keywords': ['graphics', 'processors']}})
    assert service.candidates(['graphics processors'])['results'][0]['matched_on'] == ['keywords']
    assert 'foundries' in service.candidates(['foundries'])['results'][0]['snippet']


def test_reply_fields_and_keyword_output_remain_bounded():
    doc = document('article', 'large', 'A' * 2000, summary='S' * 2000,
                   tags=[{'slug': 'large-tag', 'label': 'K' * 2000}])
    result = index([doc]).candidates(['AAA'])['results'][0]
    assert len(result['title']) <= 500 and len(result['suggested_anchor']) <= 500
    assert len(result['summary']) <= 500 and sum(map(len, result['keywords'])) <= 1000


@pytest.mark.parametrize('name', ['AT&T', 'R&D', 'The business is AT&T'])
def test_unterminated_entity_like_text_remains_searchable_and_linkable(name):
    doc = document('article', 'company', name, name)
    service = index([doc])
    assert service.candidates([name])['results'][0]['title'] == name
    assert service.validate([{'kind': 'article', 'slug': 'company'}])['all_valid']


@pytest.mark.parametrize('query', ['<script>absent</script>', '<p></p>', '&nbsp;'])
def test_literal_markup_or_entity_queries_do_not_match_unrelated_records(query):
    result = index([document('article', 'plain', 'An unrelated title')]).candidates([query])
    assert result == {'count': 0, 'results': [], 'unmatched_queries': [query]}
