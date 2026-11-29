"""Render typed content without the application routing or a database."""

from pathlib import Path
from types import SimpleNamespace
from html.parser import HTMLParser

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined, TemplateNotFound, select_autoescape

from pythoncontent.content_schema import validated_document
from pythoncontent.inline_links import linked_paragraph
from pythoncontent.legacy_media import legacy_image_url


TEMPLATES = Path(__file__).resolve().parents[2] / "src/pythoncontent/templates"


def document(kind="article", **patch):
    data = {
        "schema_version": 1, "kind": kind, "slug": "example", "title": "Example content",
        "category": "Technology", "summary": "A short summary.", "intro": "A longer introduction.",
        "cover": {"kind": "monogram", "initials": "EX", "tone": "sage"},
        "sections": [{"id": "overview", "title": "Overview", "paragraphs": ["The full description."]}],
        "sources": [{"name": "Original source", "url": "https://example.com/source"}],
        "seo": {"title": "Example SEO", "description": "Example description"},
    }
    if kind == "article":
        data.update(author="An Author", reading_minutes=4, published="2026-10-10")
    else:
        data.update(brand="Example Brand", model="Model One",
                    specifications=[{"label": "Weight", "value": "1 kg"},
                                    {"label": "Colors", "values": ["Green", "Blue"]}],
                    features=["Portable"], price={"amount": "129.99", "currency": "USD"},
                    availability="in_stock", purchase_url="https://example.com/product")
    return validated_document({**data, **patch})


def render(story):
    def url_for(name, **params):
        if name == "content_detail":
            return f"/{params['kind']}/{params['slug']}"
        if name == "content_cover_image":
            return f"/{params['kind']}/{params['slug']}/cover"
        if name == "content_gallery_image":
            return f"/{params['kind']}/{params['slug']}/images/{params['image_id']}"
        if name == "content_related_image":
            return f"/{params['kind']}/{params['slug']}/related/{params['related_kind']}/{params['related_slug']}/cover"
        if name == "static":
            return f"/static/{params['path']}"
        return "/" + name.replace("_", "/")

    environment = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html"]),
                              undefined=StrictUndefined)
    environment.globals["url_for"] = url_for
    environment.filters['linked_paragraph'] = linked_paragraph
    environment.filters['legacy_image_url'] = legacy_image_url
    request = SimpleNamespace(state=SimpleNamespace(tenant=SimpleNamespace(name="Example site")),
                              url=SimpleNamespace(path=f"/{story['kind']}/{story['slug']}"))
    try:
        template = environment.get_template(f"{story['kind']}.html")
    except TemplateNotFound:
        pytest.fail(f"Missing typed template: {story['kind']}.html")
    return template.render(story=story, request=request)


def test_article_has_reading_metadata_and_semantic_section_navigation():
    html = render(document())
    for value in ("Example content", "A short summary.", "A longer introduction.", "An Author",
                  "4 min read", 'datetime="2026-10-10"', 'href="#overview"', 'id="overview"',
                  'href="#sources-heading"', "Original source", "The full description."):
        assert value in html
    assert "Specifications" not in html


def test_article_renders_validated_youtube_video_and_native_affiliate_cta():
    html = render(document(video={'title': 'A video', 'description': 'Video context', 'youtube_id': 'X-C7zs2Gsm4'},
                           affiliate={'url': 'https://www.amazon.com/dp/B0TEST1234',
                                      'cta_label': 'Shop on Amazon', 'asin': 'B0TEST1234'}))
    assert 'src="https://www.youtube-nocookie.com/embed/X-C7zs2Gsm4"' in html
    assert 'title="A video"' in html
    assert 'loading="lazy"' in html
    assert 'href="https://www.amazon.com/dp/B0TEST1234"' in html
    assert 'rel="sponsored noopener noreferrer"' in html
    assert 'Shop on Amazon' in html


def test_article_video_and_affiliate_text_are_escaped():
    unsafe = '<img src=x onerror="alert(1)">'
    html = render(document(video={'title': unsafe, 'description': unsafe, 'youtube_id': 'X-C7zs2Gsm4'},
                           affiliate={'url': 'https://example.com/buy', 'cta_label': unsafe}))
    assert unsafe not in html
    assert '&lt;img src=x onerror=&#34;alert(1)&#34;&gt;' in html


def test_product_has_specs_features_price_and_purchase_link():
    html = render(document("product"))
    for value in ("Example Brand", "Model One", "Specifications", "Weight", "1 kg", "Colors",
                  "Green", "Blue", "Portable", "USD", "129.99", "In stock",
                  'href="https://example.com/product"', 'href="#specifications"', 'href="#features"'):
        assert value in html
    assert "min read" not in html


@pytest.mark.parametrize("kind", ["article", "product"])
def test_missing_optional_fields_render_without_empty_widgets(kind):
    patch = {"sources": [], "updated": None, "images": [], "related": [], "tags": []}
    if kind == "article":
        patch.update(author=None, published=None)
    else:
        patch.update(brand=None, model=None, specifications=[], features=[], price=None,
                     availability=None, purchase_url=None)
    html = render(document(kind, **patch))
    for value in ("None", "Keep exploring", 'href="#sources-heading"', 'id="images"',
                  "Last updated", "Specifications", 'href="#features"', "View product"):
        assert value not in html


@pytest.mark.parametrize("kind", ["article", "product"])
def test_plain_text_fields_are_escaped(kind):
    unsafe = '<img src=x onerror="alert(1)">'
    patch = {"title": unsafe, "category": unsafe, "summary": unsafe, "intro": unsafe,
             "seo": {"title": unsafe, "description": unsafe},
             "sections": [{"id": "overview", "title": unsafe, "paragraphs": [unsafe]}],
             "sources": [{"name": unsafe, "url": "https://example.com/source"}],
             "tags": [{"slug": "safe", "label": unsafe}],
             "updated": {"date": "2026-10-10", "label": unsafe}}
    if kind == "article":
        patch["author"] = unsafe
    else:
        patch.update(brand=unsafe, model=unsafe, features=[unsafe],
                     specifications=[{"label": unsafe, "value": unsafe}])
    html = render(document(kind, **patch))
    assert unsafe not in html
    assert "&lt;img src=x onerror=&#34;alert(1)&#34;&gt;" in html


@pytest.mark.parametrize("kind", ["article", "product"])
def test_s3_images_use_parent_document_routes_and_variants(kind):
    image = {"kind": "s3", "key": "private/content/example.jpg", "alt": "Cover image"}
    html = render(document(kind, cover=image,
                           images=[{"id": "detail-photo", "image": image, "caption": "Close detail",
                                    "width": 800, "height": 600}],
                           related=[{"kind": "product", "slug": "related-product", "title": "Other product",
                                     "category": "Objects", "summary": "A companion object.", "cover": image}]))
    assert f'src="/{kind}/example/cover?variant=detail"' in html
    assert f'src="/{kind}/example/images/detail-photo?variant=detail"' in html
    assert f'src="/{kind}/example/related/product/related-product/cover?variant=card"' in html
    assert 'href="/product/related-product"' in html
    assert "private/content/example.jpg" not in html
    assert "Close detail" in html and 'width="800" height="600"' in html


@pytest.mark.parametrize("kind", ["article", "product"])
def test_public_images_and_monogram_related_cards_render(kind):
    image = {"kind": "image", "src": "/static/example.jpg", "alt": "Public image"}
    html = render(document(kind, cover=image,
                           images=[{"id": "public-photo", "image": image}],
                           related=[{"kind": "biography", "slug": "someone", "title": "Someone",
                                     "category": "People", "summary": "A person's story.",
                                     "cover": {"kind": "monogram", "initials": "SO", "tone": "blue"}}]))
    assert 'src="/static/example.jpg"' in html
    assert 'alt="Public image"' in html
    assert 'href="/biography/someone"' in html
    assert "artwork-blue" in html and "SO" in html


@pytest.mark.parametrize(("availability", "label"), [("out_of_stock", "Out of stock"), ("preorder", "Preorder")])
def test_product_availability_labels(availability, label):
    assert label in render(document("product", availability=availability))


def test_related_image_routes_distinguish_matching_slugs_across_types():
    image = {"kind": "s3", "key": "private/related.jpg", "alt": "Related image"}
    related = [{"kind": kind, "slug": "matching", "title": kind.title(), "category": "Technology",
                "summary": "Related content.", "cover": image} for kind in ("article", "product")]
    html = render(document(related=related))
    for kind in ("article", "product"):
        assert f'src="/article/example/related/{kind}/matching/cover?variant=card"' in html
        assert f'href="/{kind}/matching"' in html


@pytest.mark.parametrize("kind", ["article", "product"])
def test_gallery_and_related_text_are_escaped(kind):
    unsafe = '<script>alert("unsafe")</script>'
    image = {"kind": "image", "src": "/static/example.jpg", "alt": unsafe}
    html = render(document(kind,
                           images=[{"id": "photo", "image": image, "caption": unsafe}],
                           related=[{"kind": "article", "slug": "other", "title": unsafe,
                                     "category": unsafe, "summary": unsafe, "cover": image}]))
    assert unsafe not in html
    assert 'alt="&lt;script&gt;alert(&#34;unsafe&#34;)&lt;/script&gt;"' in html
    assert "&lt;script&gt;alert(&#34;unsafe&#34;)&lt;/script&gt;" in html


@pytest.mark.parametrize("kind", ["article", "product"])
def test_each_local_navigation_link_has_a_unique_target(kind):
    class Anchors(HTMLParser):
        def __init__(self):
            super().__init__()
            self.ids = []
            self.targets = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if "id" in attrs:
                self.ids.append(attrs["id"])
            if attrs.get("href", "").startswith("#"):
                self.targets.append(attrs["href"][1:])

    parsed = Anchors()
    parsed.feed(render(document(kind, images=[{"id": "photo", "image": {
        "kind": "image", "src": "/static/example.jpg", "alt": "Photo"}}])))
    assert len(parsed.ids) == len(set(parsed.ids))
    assert set(parsed.targets) <= set(parsed.ids)
