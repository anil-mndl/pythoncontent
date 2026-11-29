"""The shared image fallback must be available before content images load."""

from html.parser import HTMLParser
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from pythoncontent.main import app


class PageAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.assets = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "img"}:
            self.assets.append((tag, dict(attrs)))


def test_shared_pages_load_available_fallback_before_content_images():
    with TestClient(app) as client:
        for path in ("/", "/biography/elon-musk", "/biography/elon-musk/images"):
            response = client.get(path)
            assert response.status_code == 200
            parsed = PageAssets()
            parsed.feed(response.text)
            fallback = next((index for index, (tag, attrs) in enumerate(parsed.assets)
                             if tag == "script" and
                             urlsplit(attrs.get("src", "")).path == "/static/images.js"), None)
            assert fallback is not None
            assert all(tag != "img" for tag, _ in parsed.assets[:fallback])
            # Loading in the head must install the capture listener immediately.
            assert "defer" not in parsed.assets[fallback][1]
            assert "async" not in parsed.assets[fallback][1]

        script = client.get("/static/images.js")
        assert script.status_code == 200
        assert "javascript" in script.headers["content-type"]
def test_stylesheet_has_a_content_version_to_avoid_stale_browser_assets():
    import re
    from fastapi.testclient import TestClient
    from pythoncontent.main import app
    with TestClient(app) as client:
        response = client.get('/')
    assert re.search(r'/static/themes/editorial/site\.css\?v=[0-9a-f]{12}', response.text)

