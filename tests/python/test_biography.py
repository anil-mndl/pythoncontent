from markupsafe import escape

from fastapi.testclient import TestClient
import pytest

from pythoncontent.main import app
from pythoncontent.mock_data import BIOGRAPHIES, sample_documents


def test_home_cards_link_to_each_biography():
    with TestClient(app) as client:
        page = client.get("/").text
        for story in BIOGRAPHIES:
            assert f'/biography/{story["slug"]}' in page


@pytest.mark.parametrize("slug,name", [(story["slug"], story["name"]) for story in BIOGRAPHIES])
def test_each_biography_has_its_own_readable_page(slug, name):
    with TestClient(app) as client:
        response = client.get(f"/biography/{slug}")
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert f"{name} · pythoncontent" in response.text
        assert "Quick facts" in response.text
        assert "In this story" in response.text
        assert "Keep exploring" in response.text
        assert 'href="http://testserver/biography"' in response.text
        assert "/static/themes/editorial/site.css" in response.text


def test_unknown_biography_returns_helpful_html_404():
    with TestClient(app) as client:
        response = client.get("/biography/unknown-person")
        assert response.status_code == 404
        assert "text/html" in response.headers["content-type"]
        assert "Biography not found" in response.text
        assert 'href="http://testserver/biography"' in response.text


def test_biography_escapes_document_text(monkeypatch):
    documents = sample_documents()
    story = next(iter(documents.values()))
    story["name"] = '<script>alert("profile")</script>'
    story["sections"] = [{"id": "overview", "title": "Overview", "paragraphs": ['<img src=x onerror="alert(1)">']}]
    monkeypatch.setattr(app.state.database, "documents", documents)
    with TestClient(app) as client:
        page = client.get(f'/biography/{story["slug"]}').text
        assert escape(story["name"]) in page
        assert escape(story["sections"][0]["paragraphs"][0]) in page
        assert story["name"] not in page


def test_related_profiles_exclude_current_and_prefer_same_category():
    with TestClient(app) as client:
        page = client.get("/biography/stevie-wonder").text
        related = page.split('id="related"')[1]
        assert "Akiko Wada" in related
        assert 'data-biography="Stevie Wonder"' not in related
        assert related.index("Akiko Wada") < related.index("Jane Pauley")


def test_elon_reference_profile_has_rich_facts_and_sections():
    with TestClient(app) as client:
        response = client.get("/biography/elon-musk")
        assert response.status_code == 200
        assert "Quick facts" in response.text
        assert "Occupations" in response.text
        assert "Education" in response.text
        assert "University of Pennsylvania" in response.text
        assert "Entrepreneur" in response.text
        assert "Engineer" in response.text
        assert 'id="background"' in response.text
        assert 'id="education"' in response.text
        assert 'id="career"' in response.text
        assert "Last updated" in response.text
        assert 'datetime="2026-10-09"' in response.text
        assert 'data-biography="Elon Musk"' in client.get("/").text


def test_multi_value_facts_render_as_safe_lists(monkeypatch):
    documents = sample_documents()
    story = next(iter(documents.values()))
    story["facts"] = [{"label":"Education", "values":["First university",'<img src=x onerror="alert(1)">']}]
    monkeypatch.setattr(app.state.database, "documents", documents)
    with TestClient(app) as client:
        page = client.get(f'/biography/{story["slug"]}').text
        assert "First university" in page
        assert escape(story["facts"][0]["values"][1]) in page
        assert str(story["facts"][0]["values"]) not in page
