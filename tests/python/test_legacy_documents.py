"""Contract tests for the pure, public legacy content projection."""
from copy import deepcopy
from datetime import date
import importlib

import pytest

from pythoncontent.content_schema import validated_document


def convert(tables):
    try:
        module = importlib.import_module('pythoncontent.legacy_documents')
    except ModuleNotFoundError:
        raise AssertionError('The legacy document converter must exist') from None
    return module.convert_legacy(tables)


def row(id, **extra):
    return dict(id=id, type='biography', title=f'Person {id}', seoUrl=f'person-{id}',
                published=1, deleted_at=None, version_id=id, **extra)


def sample():
    return {
        'content': [row(1, content_category_id=90), row(2, content_category_id=90),
                    row(3, content_category_id=90), row(4, content_category_id=90),
                    dict(row(5), published=0), dict(row(6), deleted_at='2020-01-01'),
                    dict(row(90), type='category', title='Musicians')],
        'version': [{'id': 1, 'status': 1, 'content_id': 1, 'summary': 'A musician &amp; composer.',
                     'detail': '<p>José makes music.</p><h2>Early life</h2><p>Born in Montréal.</p>'
                               '<ul><li>First record</li><li>Second record</li></ul>'
                               '<script>secret()</script><style>hidden</style><iframe>private</iframe>'
                               '<h2>Sources</h2><p><a href="https://example.org/book">Reference</a></p>'},
                    {'id': 100, 'status': 0, 'content_id': 1, 'summary': 'Wrong latest text', 'detail': '<p>Wrong version</p>'}],
        'attribute': [], 'attributekey': [], 'image': [], 'tag': [], 'content_tag': [],
    }


def test_latest_approved_html_plaintext_sections_and_public_filter():
    tables = sample()
    original = deepcopy(tables)
    result = convert(tables)
    assert tables == original
    assert len(result.documents) == 4
    doc = result.documents[0]
    assert doc['summary'] == 'A musician & composer.'
    assert doc['category'] == 'Musicians'
    assert doc['sections'][0]['paragraphs'] == ['José makes music.']
    assert doc['sections'][1]['paragraphs'] == ['Born in Montréal.', 'First record', 'Second record']
    assert doc['sources'] == [{'name': 'Reference', 'url': 'https://example.org/book'}]
    assert all(term not in str(doc) for term in ['secret()', 'hidden', '<p>', 'Wrong version', 'private'])
    assert [card['slug'] for card in doc['related']] == ['person-2', 'person-3', 'person-4']
    for document in result.documents:
        assert validated_document(document) == document
    reasons = [entry['reason'] for entry in result.report['skipped']]
    assert 'unpublished' in reasons and 'deleted' in reasons
    assert result.report['source_counts']['content'] == 7


def test_missing_versions_slug_collisions_and_legacy_aliases_are_deterministic():
    tables = {'content': [dict(row(2), seoUrl='Same'), dict(row(1), seoUrl='same'),
                          dict(row(3), seoUrl='same'), dict(row(4), seoUrl='José / Music')],
              'version': [{'id': 20, 'status': 1, 'content_id': 2, 'summary': 'Older'},
                          {'id': 21, 'status': 1, 'content_id': 2, 'summary': 'Latest'}]}
    result = convert(tables)
    assert [d['slug'] for d in result.documents] == ['same', 'same-2', 'same-3', 'jose-music']
    assert result.documents[1]['summary'] == 'Latest'
    assert 'not available' in result.documents[0]['intro'].lower()
    assert {'path': '/biography/José / Music', 'kind': 'biography', 'slug': 'jose-music'} in result.aliases
    assert {'path': '/biography/Same', 'kind': 'biography', 'slug': 'same-2'} in result.aliases
    assert convert({'content': list(reversed(tables['content'])), 'version': tables['version']}).documents == result.documents


def test_public_facts_group_values_resolve_titles_and_keep_only_http_sources():
    tables = sample()
    tables['attributekey'] = [dict(id=1, uniqueKey='occupations', displayText='Occupations', public=1),
                             dict(id=2, uniqueKey='spouse', displayText='Spouse', public=1),
                             dict(id=3, uniqueKey='secret', displayText='Private', public=0)]
    tables['attribute'] = [dict(id=1, content_id=1, attributekey_id=1, value='Composer', published=1, source='https://example.org/facts'),
                           dict(id=2, content_id=1, attributekey_id=1, value='Singer', published=1),
                           dict(id=3, content_id=1, attributekey_id=1, value='Singer', published=1),
                           dict(id=4, content_id=1, attributekey_id=2, value='', link_content_id=2, published=1, source='javascript:bad'),
                           dict(id=5, content_id=1, attributekey_id=3, value='PRIVATE', published=1),
                           dict(id=6, content_id=1, attributekey_id=1, value='FLAGGED', published=1, flag=1),
                           dict(id=7, content_id=1, attributekey_id=1, value='REMOVED', published=1, removed=1),
                           dict(id=8, content_id=1, attributekey_id=1, value='DRAFT', published=0)]
    doc = convert(tables).documents[0]
    assert doc['facts'] == [{'key': 'occupations', 'label': 'Occupations', 'values': ['Composer', 'Singer']},
                            {'key': 'spouse', 'label': 'Spouse', 'value': 'Person 2'}]
    assert doc['role'] == 'Composer, Singer'
    assert any(s['url'] == 'https://example.org/facts' for s in doc['sources'])
    assert 'PRIVATE' not in str(doc) and 'FLAGGED' not in str(doc)


@pytest.mark.parametrize('raw', [
    'Actor<br /> Television actor<br> Film producer<br/>Actor',
    '<ul><li>Actor</li><li>Television actor</li><li>Film producer</li></ul>',
    '<p>Actor</p><p>Television <b>actor</b></p><p>Film producer</p>'
    '<script>Hidden occupation</script><style>Hidden style</style>',
])
def test_fact_html_lists_preserve_distinct_multiword_occupations(raw):
    tables = sample()
    tables['attributekey'] = [dict(id=1, uniqueKey='occupations', displayText='Occupations', public=1)]
    tables['attribute'] = [dict(id=1, content_id=1, attributekey_id=1, value=raw, published=1),
                           dict(id=2, content_id=1, attributekey_id=1, value='Television actor', published=1)]
    original = deepcopy(tables)
    doc = convert(tables).documents[0]
    assert doc['facts'] == [{'key': 'occupations', 'label': 'Occupations',
                             'values': ['Actor', 'Television actor', 'Film producer']}]
    assert doc['role'] == 'Actor, Television actor, Film producer'
    assert tables == original


def test_plain_multiword_occupation_remains_one_value():
    tables = sample()
    tables['attributekey'] = [dict(id=1, uniqueKey='occupations', displayText='Occupations', public=1)]
    tables['attribute'] = [dict(id=1, content_id=1, attributekey_id=1,
                                value='Television actor', published=1)]
    assert convert(tables).documents[0]['facts'] == [
        {'key': 'occupations', 'label': 'Occupations', 'value': 'Television actor'}]


def test_safe_images_tags_child_records_and_static_articles():
    tables = sample()
    tables['content'][0]['image_id'] = 10
    tables['content'] += [dict(row(100), type='timeline', title='First performance', content_parent_id=1, timelineDate=date(2001, 1, 2)),
                          dict(row(101), type='video', title='Interview', content_parent_id=1, seoUrl='https://youtu.be/sZkP9nTZ_cA'),
                          dict(row(102), type='video', content_parent_id=1, seoUrl='https://evil.test/watch?v=sZkP9nTZ_cA'),
                          dict(row(103), type='static', title='Privacy Policy', seoUrl='privacy-policy')]
    tables['version'] += [{'id': 100, 'status': 1, 'content_id': 100, 'detail': '<p>On stage.</p>'},
                          {'id': 103, 'status': 1, 'content_id': 103, 'detail': '<h2>Your data</h2><p>Policy text.</p>'}]
    tables['image'] = [dict(id=10, content_id=1, s3Url='https://cdn.example.org/portrait one.jpg', remoteUrl='https://fallback.test/a.jpg', published=1),
                       dict(id=11, content_id=1, remoteUrl='javascript:bad', published=1),
                       dict(id=12, content_id=1, remoteUrl='https://private.test/a.jpg', published=0)]
    tables['tag'] = [dict(id=1, seoUrl='Musical / artists', title='Musical artists', published=1),
                     dict(id=2, seoUrl='hidden', title='Hidden', published=0)]
    tables['content_tag'] = [dict(content_id=1, tag_id=1), dict(content_id=1, tag_id=1), dict(content_id=1, tag_id=2)]
    result = convert(tables)
    doc = result.documents[0]
    assert doc['cover']['src'] == 'https://cdn.example.org/portrait%20one.jpg'
    assert doc['cover']['kind'] == 'image' and 'key' not in doc['cover']
    assert len(doc['images']) == 1
    assert doc['tags'] == [{'slug': 'musical-artists', 'label': 'Musical artists'}]
    assert doc['timeline'] == [{'year': 2001, 'title': 'First performance', 'description': 'On stage.'}]
    assert doc['videos'][0]['youtube_id'] == 'sZkP9nTZ_cA' and len(doc['videos']) == 1
    policy = next(d for d in result.documents if d['kind'] == 'article')
    assert policy['slug'] == 'privacy-policy' and policy['sections'][0]['paragraphs'] == ['Policy text.']
    assert all(d['cover']['kind'] == 'monogram' for d in result.documents[1:])
    assert any(s['reason'] == 'invalid_youtube_id' for s in result.report['skipped'])


def test_citations_exclude_ordinary_links_and_unsafe_urls_and_no_heading_collisions():
    result = convert({'content': [row(1)], 'version': [{'id': 1, 'status': 1, 'content_id': 1, 'detail':
        '<p>See <a href="https://example.org/navigation">another profile</a>.</p>'
        '<h2>Main</h2><p>First.</p><h2>Main</h2><p>Second.</p>'
        '<h2>heading-main</h2><p>Third.</p><h2>Sources</h2>'
        '<p><a href="javascript:alert(1)">Unsafe</a> <a href="https://example.org/ref">Reference</a></p>'} ]})
    doc = result.documents[0]
    assert doc['sources'] == [{'name': 'Reference', 'url': 'https://example.org/ref'}]
    assert len({s['id'] for s in doc['sections']}) == len(doc['sections'])
    assert validated_document(doc) == doc


def test_fact_verification_is_not_publication_and_deleted_keys_never_project():
    tables = {'content': [row(1)],
              'attributekey': [dict(id=1, uniqueKey='occupations', public=1, displayText='Occupations'),
                               dict(id=2, uniqueKey='hidden', public=1, deleted_at='2020-01-01')],
              'attribute': [dict(id=1, content_id=1, attributekey_id=1, value='Writer', published=1, verified=0),
                            dict(id=2, content_id=1, attributekey_id=2, value='Deleted fact', published=1)]}
    doc = convert(tables).documents[0]
    assert doc['facts'] == [{'key': 'occupations', 'label': 'Occupations', 'value': 'Writer'}]
    assert doc['role'] == 'Writer'
    assert doc['category'] == 'Other'


def test_related_cards_are_independent_embedded_snapshots_and_ignore_drafts():
    result = convert(sample())
    doc = result.documents[0]
    assert all(set(card) == {'slug', 'name', 'category', 'subtitle', 'summary', 'cover'} for card in doc['related'])
    result.documents[1]['cover']['initials'] = 'XX'
    result.documents[1]['summary'] = 'Changed after conversion'
    assert doc['related'][0]['cover']['initials'] != 'XX'
    assert doc['related'][0]['summary'] != 'Changed after conversion'


def test_products_remain_valid_documents_and_missing_titles_have_honest_fallbacks():
    result = convert({'content': [dict(row(1), title='', type='product', seoUrl='Camera & lenses')]})
    doc = result.documents[0]
    assert doc['kind'] == 'product' and doc['slug'] == 'camera-lenses'
    assert doc['title'] == 'Untitled product 1'
    assert validated_document(doc) == doc



def test_selected_draft_and_rejected_versions_fall_back_to_latest_approved_only():
    tables = {'content': [row(1), row(2)], 'version': [
        {'id': 1, 'content_id': 1, 'status': 0, 'summary': 'PRIVATE DRAFT'},
        {'id': 10, 'content_id': 1, 'status': 1, 'created': '2020-01-01', 'summary': 'Older approved'},
        {'id': 9, 'content_id': 1, 'status': 1, 'created': '2021-01-01', 'summary': 'Newest approved'},
        {'id': 20, 'content_id': 1, 'status': 2, 'created': '2022-01-01', 'summary': 'PRIVATE REJECTED'},
        {'id': 2, 'content_id': 2, 'status': 2, 'summary': 'PRIVATE REJECTED'},
        {'id': 21, 'content_id': 2, 'status': 1, 'summary': 'Approved biography two'},
    ]}
    result = convert(tables)
    assert result.documents[0]['summary'] == 'Newest approved'
    assert result.documents[1]['summary'] == 'Approved biography two'
    assert 'PRIVATE' not in str(result.documents)
    assert result.report['warning_counts']['fallback_version'] == 2


def test_missing_selected_version_with_only_draft_or_unknown_status_has_no_public_text():
    tables = {'content': [row(1), row(2)], 'version': [
        {'id': 10, 'content_id': 1, 'status': 0, 'summary': 'PRIVATE DRAFT', 'detail': '<p>PRIVATE BODY</p>'},
        {'id': 20, 'content_id': 2, 'summary': 'UNREVIEWED TEXT'},
    ]}
    result = convert(tables)
    assert 'PRIVATE' not in str(result.documents)
    assert 'UNREVIEWED' not in str(result.documents)
    assert all('not available' in document['summary'] for document in result.documents)
    assert result.report['warning_counts']['missing_approved_version'] == 2


def test_public_last_version_ignores_stale_even_approved_content_pointer():
    tables = {'content': [row(1)], 'version': [
        {'id': 1, 'content_id': 1, 'status': 1, 'created': '2020-01-01', 'summary': 'Stale approved text'},
        {'id': 20, 'content_id': 1, 'status': 1, 'created': '2021-01-01', 'summary': 'Tie older ID'},
        {'id': 21, 'content_id': 1, 'status': 1, 'created': '2021-01-01', 'summary': 'Public latest approved'},
        {'id': 30, 'content_id': 1, 'status': 0, 'created': '2022-01-01', 'summary': 'PRIVATE DRAFT'},
    ]}
    result = convert(tables)
    assert result.documents[0]['summary'] == 'Public latest approved'
    assert result.report['warning_counts']['fallback_version'] == 1


def test_biography_seo_keeps_keyword_title_and_description_without_changing_public_name():
    tables = sample()
    tables['content'][0]['keywords'] = 'Age, Career &amp; Family'
    doc = convert(tables).documents[0]
    assert doc['name'] == 'Person 1'
    assert doc['summary'] == 'A musician & composer.'
    assert doc['seo'] == {
        'title': 'Person 1 Age, Career & Family',
        'description': 'Person 1 Age, Career & Family | A musician & composer.',
    }


@pytest.mark.parametrize('keywords', [None, '', '   '])
def test_biography_without_keywords_keeps_plain_seo_summary(keywords):
    tables = sample()
    tables['content'][0]['keywords'] = keywords
    assert convert(tables).documents[0]['seo'] == {
        'title': 'Person 1', 'description': 'A musician & composer.'}


def test_non_biography_seo_does_not_gain_biography_keywords():
    tables = sample()
    tables['content'][0].update(type='static', keywords='Biography keywords')
    assert convert(tables).documents[0]['seo'] == {
        'title': 'Person 1', 'description': 'A musician & composer.'}


@pytest.mark.parametrize('latest_source', ['version', 'attribute', 'image', 'video'])
def test_updated_date_tracks_legacy_activity_timestamps_without_private_text(latest_source):
    tables = {'content': [row(1, image_id=7, created='2010-01-01'),
                          dict(row(10), type='video', content_parent_id=1, created='2020-01-01', published=0),
                          dict(row(11), type='video', content_parent_id=1, created='2099-01-01')],
              'version': [dict(id=1, content_id=1, status=1, summary='Public text', created='2020-01-01'),
                          dict(id=2, content_id=1, status=0, summary='PRIVATE DRAFT', created='2020-01-01')],
              'attributekey': [dict(id=1, uniqueKey='private', public=0),
                               dict(id=2, uniqueKey='__pythoncontent_v1__summary', public=0)],
              'attribute': [dict(id=1, content_id=1, attributekey_id=1, value='PRIVATE FACT', created='2020-01-01'),
                            dict(id=2, content_id=1, attributekey_id=2, value='PRIVATE METADATA', created='2099-01-01')],
              'image': [dict(id=7, content_id=1, published=0, title='PRIVATE IMAGE', created='2020-01-01'),
                        dict(id=8, content_id=1, published=1, created='2099-01-01')]}
    target = {'version': tables['version'][1], 'attribute': tables['attribute'][0],
              'image': tables['image'][0], 'video': tables['content'][1]}[latest_source]
    target['created'] = '2024-04-03 16:20:00'
    original = deepcopy(tables)
    doc = convert(tables).documents[0]
    assert doc['updated'] == {'date': '2024-04-03', 'label': 'Apr 3, 2024'}
    assert 'PRIVATE' not in str(doc)
    assert tables == original


def test_explicit_last_modified_retains_precedence_and_existing_label_format():
    tables = {'content': [row(1, lastModified='2022-04-03')],
              'version': [dict(id=1, content_id=1, status=1, summary='Public', created='2025-01-01')]}
    assert convert(tables).documents[0]['updated'] == {'date': '2022-04-03', 'label': 'April 3, 2022'}


@pytest.mark.parametrize('field', ['created', 'created_at'])
def test_updated_date_falls_back_to_source_creation_when_activity_is_undated(field):
    tables = {'content': [row(1, **{field: '2019-12-11'})],
              'version': [dict(id=1, content_id=1, status=1, summary='Public', created='invalid')]}
    assert convert(tables).documents[0]['updated'] == {'date': '2019-12-11', 'label': 'Dec 11, 2019'}


def test_inline_links_keep_offsets_after_normalizing_repeated_labels_formatting_and_entities():
    tables = {'content': [row(1)], 'version': [dict(id=1, content_id=1, status=1, detail=
        '<p>  Same <a href="https://example.org/first">Same</a>'
        '<a href="https://example.org/next">Next</a> and '
        '<a href="https://example.org/multi">  multi <b>word</b> &amp; label  </a> end.</p>'
        '<h2>Later</h2><p><a href="https://example.org/last">Last</a> paragraph.</p>')]}
    original = deepcopy(tables)
    sections = convert(tables).documents[0]['sections']
    assert sections[0]['paragraphs'] == ['Same SameNext and multi word & label end.']
    assert sections[0]['links'] == [
        {'paragraph': 0, 'start': 5, 'end': 9, 'url': 'https://example.org/first'},
        {'paragraph': 0, 'start': 9, 'end': 13, 'url': 'https://example.org/next'},
        {'paragraph': 0, 'start': 18, 'end': 36, 'url': 'https://example.org/multi'},
    ]
    assert sections[1]['links'] == [
        {'paragraph': 0, 'start': 0, 'end': 4, 'url': 'https://example.org/last'}]
    assert tables == original


def test_inline_links_discard_unsafe_heading_and_cross_block_spans_but_keep_citations():
    tables = {'content': [row(1)], 'version': [dict(id=1, content_id=1, status=1, detail=
        '<h2><a href="https://example.org/heading">Heading</a></h2>'
        '<p><a href="javascript:alert(1)">Unsafe</a> '
        '<a href="https://user:password@example.org/">Credentials</a>'
        '<script><a href="https://example.org/hidden">Hidden</a></script></p>'
        '<a href="https://example.org/cross"><p>Cross</p><p>block</p></a>'
        '<p>Read <cite><a href="https://example.org/cite">the citation</a></cite>.</p>')]}
    doc = convert(tables).documents[0]
    assert doc['sections'][0]['paragraphs'] == ['Unsafe Credentials', 'Cross', 'block', 'Read the citation.']
    assert doc['sections'][0]['links'] == [
        {'paragraph': 3, 'start': 5, 'end': 17, 'url': 'https://example.org/cite'}]
    assert doc['sources'] == [{'name': 'the citation', 'url': 'https://example.org/cite'}]
    assert 'Hidden' not in str(doc)


def test_inline_links_preserve_repeated_internal_biography_paths_and_reject_unsafe_paths():
    tables = {'content': [row(1)], 'version': [dict(id=1, content_id=1, status=1, detail=
        '<p><a href="/biography/elon-musk">Elon</a> knew '
        '<a href="/biography/amber-heard">Amber</a> and '
        '<a href="/biography/amber-heard">Amber again</a>. '
        '<a href="//evil.example/person">Bad host</a> '
        '<a href="/biography/person&#10;evil">Bad control</a> '
        '<a href="/biography/person\\evil">Bad slash</a> '
        '<a href="/%2Fevil">Bad encoding</a>.</p>')]}
    doc = convert(tables).documents[0]
    links = doc['sections'][0]['links']
    assert [link['url'] for link in links] == [
        '/biography/elon-musk', '/biography/amber-heard', '/biography/amber-heard']
    paragraph = doc['sections'][0]['paragraphs'][0]
    assert [paragraph[link['start']:link['end']] for link in links] == ['Elon', 'Amber', 'Amber again']
    assert doc['sources'] == []
