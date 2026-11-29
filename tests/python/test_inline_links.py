"""Validated inline links preserve text while escaping every rendered segment."""
import importlib
from copy import deepcopy

from markupsafe import Markup
import pytest
from pydantic import ValidationError

from pythoncontent.content_schema import Section, validated_document
from pythoncontent.mock_data import BIOGRAPHIES


def render(section, index=0):
    try:
        module = importlib.import_module('pythoncontent.inline_links')
    except ModuleNotFoundError:
        raise AssertionError('The safe inline-link renderer must exist') from None
    return module.linked_paragraph(section, index)


def section(**extra):
    return dict(id='overview', title='Overview', paragraphs=['A & <friend> visits Example.'], **extra)


def test_plain_paragraphs_are_escaped_and_old_document_shape_stays_unchanged():
    original = section()
    assert Section.model_validate(original).model_dump(mode='json', exclude_none=True) == original
    payload = dict(BIOGRAPHIES[0], sections=[original])
    assert validated_document(payload)['sections'] == [original]
    html = render(original)
    assert isinstance(html, Markup)
    assert html == 'A &amp; &lt;friend&gt; visits Example.'


def test_linked_paragraph_escapes_text_label_and_url_attributes():
    item = dict(id='overview', title='Overview', paragraphs=['<x> & hello <world> tail'], links=[
        dict(paragraph=0, start=6, end=19, url='https://example.org/?q="&a=1')])
    assert render(item) == ('&lt;x&gt; &amp; <a href="https://example.org/?q=%22&amp;a=1" '
                            'class="text-forest underline underline-offset-4">hello &lt;world&gt;</a> tail')


def test_consecutive_links_and_paragraph_selection_render_exact_positions():
    item = dict(id='overview', title='Overview', paragraphs=['Same SameNext.', 'Other paragraph'], links=[
        dict(paragraph=0, start=5, end=9, url='https://example.org/one'),
        dict(paragraph=0, start=9, end=13, url='https://example.org/two')])
    html = render(item)
    assert html.startswith('Same <a ')
    assert '>Same</a><a ' in html and '>Next</a>.' in html
    assert render(item, 1) == 'Other paragraph'


@pytest.mark.parametrize('path', ['/biography/elon-musk', '/biography/amber-heard', '/article/early-life', '/product/model-3'])
def test_safe_canonical_internal_content_links_validate_and_render(path):
    item = section(links=[dict(paragraph=0, start=20, end=27, url=path)])
    parsed = Section.model_validate(item).model_dump(mode='json', exclude_none=True)
    assert parsed['links'][0]['url'] == path
    assert f'href="{path}"' in render(item)


@pytest.mark.parametrize('url', [
    '//evil.example/biography/person', '/%2Fevil', '/biography/person\\evil',
    '/biography/person\nevil', 'https://example.org/\nunsafe', 'javascript:alert(1)',
    '/biography/../person', '/biography/Person', '/settings',
])
def test_unsafe_or_noncanonical_internal_urls_are_rejected(url):
    with pytest.raises(ValidationError):
        Section.model_validate(section(links=[dict(paragraph=0, start=20, end=27, url=url)]))


@pytest.mark.parametrize('links', [
    [dict(paragraph=1, start=0, end=1, url='https://example.org/')],
    [dict(paragraph=0, start=0, end=100, url='https://example.org/')],
    [dict(paragraph=0, start=5, end=5, url='https://example.org/')],
    [dict(paragraph=0, start=5, end=4, url='https://example.org/')],
    [dict(paragraph=0, start=-1, end=4, url='https://example.org/')],
    [dict(paragraph=0, start=0, end=5, url='https://example.org/'),
     dict(paragraph=0, start=4, end=8, url='https://example.org/')],
    [dict(paragraph=0, start=5, end=8, url='https://example.org/'),
     dict(paragraph=0, start=0, end=4, url='https://example.org/')],
    [dict(paragraph=0, start=0, end=4, url='javascript:alert(1)')],
    [dict(paragraph=True, start=0, end=4, url='https://example.org/')],
])
def test_invalid_link_positions_and_unsafe_urls_are_rejected(links):
    with pytest.raises(ValidationError):
        Section.model_validate(section(links=links))


def test_renderer_rejects_unvalidated_link_spans_and_raw_html_input():
    with pytest.raises(ValidationError):
        render(section(links=[dict(paragraph=0, start=0, end=999, url='https://example.org/')]))
    with pytest.raises(ValidationError):
        render('<p>Raw HTML</p>')


def test_linked_sections_roundtrip_through_native_api_presentation_metadata():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from pythoncontent.legacy_database import LegacyPostgresDatabase
    from pythoncontent.legacy_schema import legacy_metadata

    engine = create_engine('sqlite://')
    legacy_metadata().create_all(engine)
    payload = deepcopy(BIOGRAPHIES[0])
    payload['sections'] = [section(links=[
        dict(paragraph=0, start=20, end=27, url='https://example.org/profile')])]
    payload = validated_document(payload)
    db = LegacyPostgresDatabase(sessionmaker(engine))
    assert db.create_content(payload) == payload
    assert db.get_by_slug(payload['slug']) == payload
