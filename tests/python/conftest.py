import os

import pytest

# Tests must never select credentials from the developer's live environment.
os.environ['PYTHONCONTENT_DATABASE_BACKEND'] = 'mock'
os.environ['PYTHONCONTENT_TENANTS'] = ''

from pythoncontent.main import app


@pytest.fixture(autouse=True)
def fresh_page_cache(monkeypatch):
    # Each test represents a fresh process cache; app itself is a shared fixture.
    if hasattr(app.state, "page_cache"):
        from pythoncontent.page_cache import PageCache
        monkeypatch.setattr(app.state, "page_cache", PageCache())
