"""Archived public portraits remain usable after the original domain moves."""
from copy import deepcopy
from importlib import import_module

from pythoncontent.mock_data import BIOGRAPHIES
from pythoncontent.rendering import templates
from test_theme_contract import request_for


def media():
    try:
        return import_module('pythoncontent.legacy_media')
    except ModuleNotFoundError:
        raise AssertionError('The legacy media resolver must exist') from None


def test_cached_source_resolves_locally_and_unknown_images_keep_their_url(monkeypatch):
    module = media()
    source = 'https://s3.amazonaws.com/twsl.prod/portrait.jpg'
    target = '/static/legacy-images/' + 'a' * 24 + '.jpg'
    monkeypatch.setattr(module, 'PORTRAITS', {source:target})
    assert module.legacy_image_url(source) == target
    assert module.legacy_image_url('https://example.org/other.jpg') == 'https://example.org/other.jpg'


def test_biog_uses_archived_portrait_without_changing_the_document(monkeypatch):
    module = media()
    story = deepcopy(BIOGRAPHIES[0])
    source = 'https://s3.amazonaws.com/twsl.prod/portrait.jpg'
    target = '/static/legacy-images/' + 'a' * 24 + '.jpg'
    story['cover'] = {'kind':'image', 'src':source, 'alt':'A portrait'}
    original = deepcopy(story)
    monkeypatch.setattr(module, 'PORTRAITS', {source:target})
    html = templates.TemplateResponse(request=request_for('biog'), name='biography.html', context={'story':story}).body.decode()
    assert f'src="{target}"' in html
    assert story == original
