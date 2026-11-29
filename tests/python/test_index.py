from fastapi.testclient import TestClient

from pythoncontent.main import app


def test_index_renders_biographies_and_local_styles():
    with TestClient(app) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "Every life has" in response.text
        assert 'data-biography="Stevie Wonder"' in response.text
        assert 'data-biography="Jane Pauley"' in response.text
        assert "/static/themes/editorial/site.css" in response.text
        assert client.get("/static/site.css").status_code == 200


def test_search_and_category_work_together():
    with TestClient(app) as client:
        response = client.get("/", params={"q": "  STEVIE  ", "category": "Music"})
        assert response.status_code == 200
        assert 'data-biography="Stevie Wonder"' in response.text
        assert 'data-biography="Jane Pauley"' not in response.text
        assert "1 story" in response.text
        response = client.get("/", params={"q": "Stevie", "category": "Film"})
        assert "No stories found" in response.text


def test_empty_search_result_escapes_user_input():
    with TestClient(app) as client:
        response = client.get("/", params={"q": '<script>alert("x")</script>'})
        assert response.status_code == 200
        assert "No stories found" in response.text
        assert '<script>alert("x")</script>' not in response.text
        assert "&lt;script&gt;" in response.text


def test_health_still_uses_mock_database():
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok", "database": "mock"}
