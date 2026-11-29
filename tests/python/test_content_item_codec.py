"""The native content_items JSON stays the shared application's source of truth."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib
import importlib.util

import pytest

from pythoncontent.content_schema import validated_document
from pythoncontent.mock_data import sample_documents


def codec():
    assert importlib.util.find_spec('pythoncontent.content_item_codec'), 'Native content_items codec is missing'
    return importlib.import_module('pythoncontent.content_item_codec')


def native(kind='BIOGRAPHY', **patch):
    document = {
        'full_name': 'John Walsh', 'title': 'A useful article', 'summary': 'An advocate.',
        'seo_title': 'The SEO title', 'seo_description': 'The SEO description',
        'hero_image_url': 'https://example.com/portrait.jpg',
        'body_html': '<p>First page <em>text</em>.</p><script>secret()</script>',
        'body_html_page_1': '<h2>Career</h2><p>Second page &amp; advocacy.</p>',
        'quick_facts': [{'label': 'Profession', 'value': 'TV personality'},
                        {'label': 'Wife', 'value': 'Reve Walsh'}],
        'youtube_embed_url': 'https://www.youtube.com/embed/X-C7zs2Gsm4',
        'locked': True, 'article_type': 'standard', 'foreign_field': {'keep': ['exact']},
    }
    document.update(patch)
    return {'id': 8, 'kind': kind, 'slug': 'john-walsh' if kind == 'BIOGRAPHY' else 'useful-article',
            'document': document, 'is_published': True,
            'published_at': '2026-11-20T10:00:00+00:00', 'updated_at': '2026-11-21T10:00:00+00:00'}


def test_projects_both_native_biography_pages_and_facts_as_safe_text():
    row = native()
    original = deepcopy(row)
    result = codec().project_content_item(row)
    assert result == validated_document(result)
    assert result['name'] == 'John Walsh'
    assert result['facts'][1] == {'label': 'Wife', 'value': 'Reve Walsh'}
    assert [p for s in result['sections'] for p in s['paragraphs']] == ['First page text.', 'Second page & advocacy.']
    assert result['videos'][0]['youtube_id'] == 'X-C7zs2Gsm4'
    assert result['seo'] == {'title': 'The SEO title', 'description': 'The SEO description'}
    assert 'foreign_field' not in result
    assert row == original


def test_fact_edit_preserves_native_html_second_page_locked_and_unknown_fields():
    row = native()
    data = codec().project_content_item(row)
    data['facts'][1]['value'] = 'Reve Drew Walsh'
    saved = codec().encode_content_item(data, existing=row['document'])
    assert saved['quick_facts'][1]['value'] == 'Reve Drew Walsh'
    for key in ('body_html', 'body_html_page_1', 'locked', 'foreign_field'):
        assert saved[key] == row['document'][key]
    assert codec().project_content_item({**row, 'document': saved}) == data


def test_body_edit_writes_escaped_native_html_and_clears_old_second_page():
    row = native()
    data = codec().project_content_item(row)
    data['sections'] = [{'id': 'new-section', 'title': 'A <new> title', 'paragraphs': ['<img src=x onerror=alert(1)>']}]
    saved = codec().encode_content_item(data, existing=row['document'])
    assert '<img ' not in saved['body_html']
    assert '&lt;img ' in saved['body_html']
    assert not saved.get('body_html_page_1')
    assert codec().project_content_item({**row, 'document': saved}) == data


@pytest.mark.parametrize('variant', ['youtube', 'amazon', 'standard'])
def test_native_article_variants_remain_articles(variant):
    row = native('ARTICLE', article_type=variant, amazon={
        'url': 'https://www.amazon.com/dp/B0TEST1234', 'asin': 'B0TEST1234', 'cta_label': 'Shop on Amazon'})
    result = codec().project_content_item(row)
    assert result['kind'] == 'article'
    assert result['title'] == 'A useful article'
    if variant == 'youtube':
        assert result['video']['youtube_id'] == 'X-C7zs2Gsm4'
    if variant == 'amazon':
        assert result['affiliate'] == {'url': 'https://www.amazon.com/dp/B0TEST1234',
                                      'asin': 'B0TEST1234', 'cta_label': 'Shop on Amazon'}


def test_invalid_native_video_and_affiliate_urls_do_not_reach_public_contract():
    result = codec().project_content_item(native('ARTICLE', article_type='youtube', youtube_embed_url='https://evil.example/embed/X-C7zs2Gsm4'))
    assert 'video' not in result
    result = codec().project_content_item(native('ARTICLE', article_type='amazon', amazon={'url': 'javascript:alert(1)'}))
    assert 'affiliate' not in result


def test_all_biography_api_fields_round_trip_without_a_whole_payload_copy():
    data = next(iter(sample_documents().values()))
    saved = codec().encode_content_item(data)
    row = native(document=saved)
    row['document'] = saved
    row['slug'] = data['slug']
    assert codec().project_content_item(row) == data
    assert saved['full_name'] == data['name']
    assert 'document' not in saved and 'payload' not in saved and '_pythoncontent' not in saved
    assert not any(value == data for value in saved.values())


def test_native_edits_invalidate_corresponding_api_overrides():
    row = native()
    data = codec().project_content_item(row)
    data['sections'][0]['id'] = 'custom-id'
    data['cover']['alt'] = 'Custom cover description'
    data['facts'][0]['key'] = 'occupation'
    data['facts'][0]['values'] = ['Writer', 'Presenter']
    del data['facts'][0]['value']
    saved = codec().encode_content_item(data, row['document'])
    saved['body_html'] = '<h2>New body</h2><p>External native body edit.</p>'
    saved['body_html_page_1'] = ''
    saved['quick_facts'][0]['value'] = 'Investigator'
    saved['hero_image_url'] = 'https://example.com/new.jpg'
    result = codec().project_content_item({**row, 'document': saved})
    assert result['sections'][0]['paragraphs'] == ['External native body edit.']
    assert result['sections'][0]['id'] != 'custom-id'
    assert result['facts'][0] == {'label': 'Profession', 'value': 'Investigator'}
    assert result['cover']['src'] == 'https://example.com/new.jpg'
    assert result['cover']['alt'] == 'John Walsh'


def test_product_requires_explicit_native_marker_and_round_trips():
    data = {
        'schema_version': 1, 'kind': 'product', 'slug': 'a-product', 'title': 'A product',
        'category': 'Objects', 'summary': 'A useful object', 'intro': 'About the object',
        'cover': {'kind': 'monogram', 'initials': 'AP', 'tone': 'sand'},
        'sections': [{'id': 'details', 'title': 'Details', 'paragraphs': ['Useful details.']}],
        'sources': [], 'seo': {'title': 'Product SEO', 'description': 'Product description'},
        'brand': 'Brand', 'model': 'Model', 'features': ['Portable'],
        'specifications': [{'label': 'Weight', 'values': ['1 kg', '2 kg']}],
        'price': {'amount': '12.0000', 'currency': 'USD'}, 'purchase_url': 'https://example.com/buy',
    }
    data = validated_document(data)
    saved = codec().encode_content_item(data)
    assert saved['_pythoncontent_kind'] == 'product'
    assert codec().project_content_item({**native('ARTICLE'), 'slug': data['slug'], 'document': saved}) == data


def test_missing_api_publication_date_survives_database_insert_timestamp():
    row = native('ARTICLE')
    data = codec().project_content_item(row)
    del data['published']
    saved = codec().encode_content_item(data)
    assert codec().project_content_item({**row, 'document': saved}) == data


@pytest.mark.parametrize('metadata', [None, [], 'invalid', 4])
def test_malformed_extension_dependency_metadata_is_ignored(metadata):
    row = native()
    row['document']['_pythoncontent_dependencies'] = metadata
    row['document']['_pythoncontent_sections'] = None
    assert codec().project_content_item(row)['sections'][0]['paragraphs'] == ['First page text.']


def test_invalid_matching_extension_falls_back_to_safe_native_projection():
    row = native()
    data = codec().project_content_item(row)
    data['sections'][0]['id'] = 'custom-heading'
    saved = codec().encode_content_item(data, row['document'])
    saved['_pythoncontent_sections'] = [{'id': 'main', 'title': 'Reserved anchor', 'paragraphs': ['Bad metadata.']}]
    result = codec().project_content_item({**row, 'document': saved})
    assert result['sections'][0]['id'] != 'main'
    assert result['sections'][0]['paragraphs'] == ['First page text.']


def test_unknown_native_document_and_kind_fields_are_preserved_as_user_data():
    row = native(document={'foreign': 'data'})
    # `kind` is a document field here, separate from the table's kind column.
    row['document']['kind'] = 'unrelated metadata'
    data = codec().project_content_item(row)
    data['facts'][0]['value'] = 'Advocate'
    saved = codec().encode_content_item(data, row['document'])
    assert saved['document'] == {'foreign': 'data'}
    assert saved['kind'] == 'unrelated metadata'
    assert saved['body_html'] == row['document']['body_html']


@pytest.mark.parametrize('omit', [False, True])
def test_external_publication_date_changes_invalidate_api_publication_override(omit):
    row = native('ARTICLE')
    data = codec().project_content_item(row)
    if omit:
        del data['published']
    data['summary'] = 'An API summary edit.'
    saved = codec().encode_content_item(data, row['document'], published_at=row['published_at'])
    assert codec().project_content_item({**row, 'document': saved}) == data
    result = codec().project_content_item({**row, 'document': saved, 'published_at': '2027-02-04T17:00:00+00:00'})
    assert result['published'] == '2027-02-04'


def test_editing_one_fact_preserves_unknown_native_fact_metadata():
    row = native()
    row['document']['quick_facts'][1].update(source='https://example.com/source', value='<em>Reve Walsh</em>')
    data = codec().project_content_item(row)
    data['facts'][0]['value'] = 'Advocate'
    saved = codec().encode_content_item(data, row['document'])
    assert saved['quick_facts'][1] == row['document']['quick_facts'][1]


@pytest.mark.parametrize('as_string', [False, True])
def test_publication_projection_uses_utc_date_across_database_session_timezones(as_string):
    instant = datetime(2026, 11, 29, 2, 15, tzinfo=timezone.utc)
    local_instant = instant.astimezone(timezone(timedelta(hours=-5)))
    if as_string:
        instant, local_instant = instant.isoformat(), local_instant.isoformat()
    row = {**native('ARTICLE'), 'published_at': instant}
    expected = codec().project_content_item(row)
    assert expected['published'] == '2026-11-29'
    assert codec().project_content_item({**row, 'published_at': local_instant}) == expected


def test_omitted_publication_date_override_survives_database_timezone_conversion():
    instant = datetime(2026, 11, 29, 2, 15, tzinfo=timezone.utc)
    local_instant = instant.astimezone(timezone(timedelta(hours=-5)))
    row = {**native('ARTICLE'), 'published_at': instant}
    data = codec().project_content_item(row)
    del data['published']
    saved = codec().encode_content_item(data, row['document'], published_at=instant)
    assert codec().project_content_item({**row, 'document': saved, 'published_at': local_instant}) == data
