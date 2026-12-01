"""ODSSF's original Laravel provider IDs and placements stay theme-owned."""
from copy import deepcopy
import json

import pytest
from fastapi.testclient import TestClient

from pythoncontent.main import create_app
from pythoncontent.themes import get_theme

ANALYTICS = 'UA-56819284-1'
PUBLISHER = 'ca-pub-5776933569691613'
SLOT = '3893930489'


def application():
    tenants = [
        {'id':'default','name':'ODSSF','domains':['odssf.example','www.odssf.example'],'theme':'odssf'},
        {'id':'plain','name':'Plain','domains':['plain.example'],'theme':'editorial'},
        {'id':'biog','name':'Biog','domains':['biog.example'],'theme':'biog'},
        {'id':'modern','name':'Modern','domains':['modern.example'],'theme':'modern'},
    ]
    app = create_app(environ={'DATABASE_BACKEND':'mock','TENANTS':json.dumps(tenants)})
    story = app.state.database.get_by_slug('elon-musk')
    for tenant in tenants[1:]:
        app.state.database.for_tenant(tenant['id']).create(deepcopy(story))
    return app


def page(client, path, host='odssf.example', **headers):
    return client.get(path, headers={'Host':host, **headers})


def test_odssf_reuses_editorial_style_with_a_separate_cache_namespace():
    theme = get_theme('odssf')
    assert theme.css_path == get_theme('editorial').css_path
    assert theme.version != get_theme('editorial').version


@pytest.mark.parametrize('path', ['/', '/biography/elon-musk', '/articles', '/article/reading-a-life',
                                  '/static/privacy-policy', '/contact', '/biography/missing-person'])
def test_original_analytics_appears_once_at_body_start(path):
    with TestClient(application()) as client:
        html = page(client,path).text
        assert html.count("ga('create', '" + ANALYTICS + "', 'auto')") == 1
        assert html.count("ga('send', 'pageview')") == 1
        assert html.index('<body') < html.index('www.google-analytics.com/analytics.js') < html.index('Skip to content')
        assert 'UA-144678563-1' not in html


def test_biography_ad_and_affiliates_match_original_positions():
    with TestClient(application()) as client:
        html = page(client,'/biography/elon-musk').text
        assert html.count('pagead2.googlesyndication.com/pagead/js/adsbygoogle.js') == 1
        assert html.count(f'data-ad-client="{PUBLISHER}"') == 1
        assert html.count(f'data-ad-slot="{SLOT}"') == 1
        assert 'data-ad-format="autorelaxed"' in html
        assert html.index('data-ad-placement="profile"') < html.index('id="facts-heading"')
        assert html.index('Last updated') < html.index('data-ad-placement="below-content"') < html.index('id="related"')
        assert html.index('id="related"') < html.index('data-ad-placement="after-related"')
        assert 'https://amzn.to/2uCr69U' in html
        assert 'https://amzn.to/384GXvm' in html
        assert 'enable_page_level_ads' not in html


def test_article_ad_and_trade_in_banner_keep_original_positions():
    from pythoncontent.rendering import templates
    from test_theme_contract import request_for
    story = application().state.database.get_content('article','reading-a-life')
    story['updated'] = {'date':'2021-08-17','label':'Aug 17, 2021'}
    html = templates.TemplateResponse(request_for('odssf'), 'article.html', context={'story':story}).body.decode()
    assert html.count(f'data-ad-slot="{SLOT}"') == 1
    assert html.index('data-ad-placement="article-profile"') < html.index('In this article')
    assert html.index('data-ad-placement="below-content"') > html.index('Last updated')
    assert 'https://amzn.to/2JvWOZy' in html


@pytest.mark.parametrize('path', ['/', '/articles', '/contact', '/static/privacy-policy',
                                  '/biography/elon-musk/images', '/biography/elon-musk/video',
                                  '/biography/missing-person', '/product/field-notebook'])
def test_manual_ads_are_limited_to_original_detail_page_types(path):
    with TestClient(application()) as client:
        html = page(client,path).text
        assert PUBLISHER not in html
        assert 'amzn.to/' not in html


def test_imported_static_articles_have_analytics_without_commercial_slots():
    with TestClient(application()) as client:
        article = deepcopy(client.app.state.database.get_content('article','reading-a-life'))
        article['slug'] = 'about-us'
        client.app.state.database.create_content(article)
        html = page(client,'/article/about-us').text
        assert ANALYTICS in html and PUBLISHER not in html and 'amzn.to/' not in html


def test_codes_do_not_cross_other_themes_or_cached_alias_hosts():
    with TestClient(application()) as client:
        for host in ['odssf.example','www.odssf.example','plain.example','biog.example','modern.example']:
            first = page(client,'/biography/elon-musk',host)
            cached = page(client,'/biography/elon-musk',host)
            assert first.status_code == cached.status_code == 200
            assert cached.headers['X-Page-Cache'] == 'HIT'
            assert first.content == cached.content
            assert (ANALYTICS in first.text) == host.endswith('odssf.example')
            assert (PUBLISHER in first.text) == host.endswith('odssf.example')


def test_provider_cookies_preserve_cache_hits_for_odssf():
    with TestClient(application()) as client:
        for cookie in ['_ga=GA1.1.123; _gid=GA1.1.456; _gat=1','__gads=ID=abc; __gpi=UID=abc']:
            first = page(client,'/',Cookie=cookie)
            cached = page(client,'/',Cookie=cookie)
            assert first.headers['X-Page-Cache'] in {'MISS','HIT'}
            assert cached.headers['X-Page-Cache'] == 'HIT'
            assert page(client,'/',Cookie=cookie+'; session=private').headers['X-Page-Cache'] == 'BYPASS'


def test_original_banner_files_are_served_locally():
    with TestClient(application()) as client:
        for name in ['amzn-join-prime.jpg','amzn-wed-registry.jpg','trade-in-offer.jpg']:
            response = page(client,'/static/themes/odssf/'+name)
            assert response.status_code == 200 and response.headers['content-type'] == 'image/jpeg'
            assert len(response.content) > 1000
