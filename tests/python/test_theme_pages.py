"""Every public page family shares its data and accessibility contracts."""

from copy import deepcopy
from html.parser import HTMLParser

import pytest

from pythoncontent.catalog import CatalogPage
from pythoncontent.content_schema import validated_document
from pythoncontent.mock_data import BIOGRAPHIES, sample_type_documents
from pythoncontent.public_pages import ABOUT, CONTACT, POLICIES
from pythoncontent.rendering import templates
from test_theme_contract import request_for


def catalog_context(stories=None, **patch):
    stories = [BIOGRAPHIES[0]] if stories is None else stories
    results = CatalogPage(stories, len(stories), 1, 9)
    return dict(mode="home", query="", category=None, categories=[], sort="name",
                results=results, stories=stories, prompt=False, page_numbers=[], **patch)


def cases():
    story = BIOGRAPHIES[0]
    yield "index.html", catalog_context(), story["name"]
    catalog = catalog_context()
    catalog["mode"] = "search"
    yield "catalog.html", catalog, "Search results"
    yield "categories.html", {"categories": []}, "No categories yet"
    yield "topics.html", {"topics": []}, "No topics yet"
    yield "discovery.html", {**catalog, "title": "Music", "description": "Connected lives", "topic": True}, "Stories to explore"
    yield "biography.html", {"story": story}, "Quick facts"
    for document in sample_type_documents().values():
        yield f"{document['kind']}.html", {"story": document}, document["title"]
    yield "biography_images.html", {"story": story, "mode": "images"}, "Photo gallery"
    yield "biography_media.html", {"story": story, "mode": "videos"}, "Videos"
    yield "biography_media.html", {"story": story, "mode": "timeline", "events": []}, "A timeline to come"
    video = {"title": "An interview", "description": "In their own words", "youtube_id": "abcdefghijk"}
    yield "video.html", {"story": story, "video": video}, "youtube-nocookie.com"
    for page in [ABOUT, *POLICIES.values()]:
        yield "public_page.html", {"page": page}, page["heading"]
    yield "contact.html", {"page": CONTACT, "subject": ""}, "contact-preview"
    yield "not_found.html", {}, "Biography not found"
    yield "catalog_not_found.html", {"title": "Page not found"}, "Page not found"
    yield "content_not_found.html", {}, "Content not found"


class Landmarks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag == "a" and attrs.get("href", "").startswith("#"):
            self.links.append(attrs["href"][1:])


@pytest.mark.parametrize("theme", ["editorial", "modern", "biog", "odssf"])
@pytest.mark.parametrize("name,context,expected", list(cases()), ids=lambda value: value if isinstance(value, str) else None)
def test_all_page_families_preserve_content_and_accessible_landmarks(theme, name, context, expected):
    original = deepcopy(context)
    html = templates.TemplateResponse(request=request_for(theme), name=name, context=context).body.decode()
    assert expected in html
    assert f'data-theme="{theme}"' in html
    assert 'aria-label="Main navigation"' in html
    assert 'aria-label="Footer navigation"' in html
    assert 'href="#main"' in html
    assert "/static/images.js" in html
    assert context == original
    landmarks = Landmarks()
    landmarks.feed(html)
    assert len(landmarks.ids) == len(set(landmarks.ids))
    assert set(landmarks.links) <= set(landmarks.ids)


def test_modern_has_its_own_home_layout_and_card_presentation():
    html = templates.TemplateResponse(request=request_for("modern"), name="index.html", context=catalog_context()).body.decode()
    assert 'class="modern-hero"' in html
    assert 'class="modern-card"' in html
    assert "People in focus" in html
    assert "Every life has" not in html
    assert BIOGRAPHIES[0]["summary"] in html


def test_biog_home_has_brand_search_and_database_driven_cards():
    html = templates.TemplateResponse(request=request_for("biog"), name="index.html", context=catalog_context()).body.decode()
    assert 'data-theme="biog"' in html
    assert 'aria-label="Search biographies"' in html
    assert 'name="q"' in html
    assert 'biog<span' in html
    assert 'data-biography=' in html
    assert BIOGRAPHIES[0]['summary'] in html
    assert '/login' not in html and '/register' not in html


def test_biog_detail_preserves_body_and_renders_individual_occupation_chips():
    story = deepcopy(BIOGRAPHIES[0])
    story['facts'] = [{'key': 'occupations', 'label': 'Occupations',
                       'values': ['Actor', 'Television actor', 'Film producer']}]
    html = templates.TemplateResponse(request=request_for('biog'), name='biography.html', context={'story':story}).body.decode()
    assert 'class="biog-fact-values"' in html
    for value in story['facts'][0]['values']:
        assert f'>{value}</a>' in html
    for section in story['sections']:
        assert section['title'] in html
        for paragraph in section['paragraphs']:
            from markupsafe import escape
            assert str(escape(paragraph)) in html
    assert story['seo']['title'] in html


def test_biog_canonical_preserves_collection_pagination_and_omits_tracking():
    request = request_for('biog', '/biography?page=2&utm_source=preview')
    html = templates.TemplateResponse(request=request, name='catalog.html', context=catalog_context()).body.decode()
    assert '<link rel="canonical" href="https://example.test/biography?page=2">' in html


def test_biog_shell_ids_cannot_collide_with_valid_document_sections():
    story = deepcopy(BIOGRAPHIES[0])
    story['sections'] = [{'id':'header-search', 'title':'Header search', 'paragraphs':['A valid section.']}]
    story = validated_document(story)
    html = templates.TemplateResponse(request=request_for('biog'), name='biography.html', context={'story':story}).body.decode()
    landmarks = Landmarks()
    landmarks.feed(html)
    assert len(landmarks.ids) == len(set(landmarks.ids))
@pytest.mark.parametrize("theme", ["editorial", "modern", "biog", "odssf"])
@pytest.mark.parametrize("kind", ["biography", "article", "product"])
def test_document_text_is_escaped_and_optional_collections_may_be_empty(theme, kind):
    story = deepcopy(BIOGRAPHIES[0] if kind == "biography" else next(
        document for document in sample_type_documents().values() if document["kind"] == kind))
    unsafe = '<script>alert("theme")</script>'
    story.update(summary=unsafe, intro=unsafe, tags=[], sources=[], images=[], related=[])
    story["sections"] = [{"id": "overview", "title": "Overview", "paragraphs": [unsafe]}]
    if kind == "biography":
        story.update(name=unsafe, facts=[], videos=[], timeline=[])
    else:
        story["title"] = unsafe
    story = validated_document(story)
    html = templates.TemplateResponse(request=request_for(theme), name=f"{kind}.html", context={"story": story}).body.decode()
    assert unsafe not in html
    assert "&lt;script&gt;alert(&#34;theme&#34;)&lt;/script&gt;" in html
    assert ">None<" not in html


@pytest.mark.parametrize("theme", ["editorial", "modern", "biog", "odssf"])
def test_catalog_empty_and_prompt_states_remain_actionable(theme):
    for prompt, expected in [(False, "No stories found"), (True, "Who are you curious about?")]:
        context = catalog_context([])
        context.update(mode="search", prompt=prompt, query='<img src=x onerror="x">')
        html = templates.TemplateResponse(request=request_for(theme), name="catalog.html", context=context).body.decode()
        assert expected in html
        assert '<img src=x onerror="x">' not in html
        assert 'role="search"' in html and '<label for="search"' in html


@pytest.mark.parametrize("theme", ["editorial", "modern", "biog", "odssf"])
def test_card_media_keeps_parent_routes_and_private_keys_out_of_html(theme):
    story = deepcopy(BIOGRAPHIES[0])
    story["cover"] = {"kind": "s3", "key": "private/site/media.jpg", "alt": "A portrait"}
    response = templates.TemplateResponse(request=request_for(theme), name="index.html",
                                          context=catalog_context([story]))
    html = response.body.decode()
    assert "biography/cover/image?variant=card" in html
    assert "private/site/media.jpg" not in html
    assert 'alt="A portrait"' in html
