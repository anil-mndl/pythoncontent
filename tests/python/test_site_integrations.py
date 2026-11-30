"""Biog owns its always-on provider code; other themes and caches stay isolated."""

import json

import pytest
from fastapi.testclient import TestClient

from pythoncontent.main import create_app
from pythoncontent.tenancy import Tenant, TenantRegistry

PUBLISHER = 'ca-pub-1958422998024560'
ANALYTICS = 'UA-144678563-1'
SLOTS = ['9447185074', '7550460105', '5498177686']


def configuration(theme='biog', **values):
    tenants = [
        {'id':'default','name':'Biog','domains':['biog.example','www.biog.example'],
         'theme':theme},
        {'id':'people','name':'People','domains':['people.example'],
         'theme':'modern'},
    ]
    return {'DATABASE_BACKEND':'mock','TENANTS':json.dumps(tenants), **values}


def obsolete_snippets(prefix):
    return {f'{prefix}_ADS_HEAD_CODE':'<script>obsoleteAdHead()</script>',
            f'{prefix}_ADS_BODY_CODE':'<div>obsoleteAdBody</div>',
            f'{prefix}_ANALYTICS_HEAD_CODE':'<script>obsoleteAnalyticsHead()</script>',
            f'{prefix}_ANALYTICS_BODY_CODE':'<noscript>obsoleteAnalyticsBody</noscript>'}


def test_biog_provider_code_needs_no_env_switches():
    with TestClient(create_app(environ=configuration(**obsolete_snippets('BIOG')))) as client:
        for path in ['/', '/biography/elon-musk']:
            html = client.get(path, headers={'Host':'biog.example'}).text
            assert (PUBLISHER in html) == (path == '/biography/elon-musk')
            assert ANALYTICS in html
            assert ('data-ad-placement=' in html) == (path == '/biography/elon-musk')
            assert all(code not in html for code in obsolete_snippets('BIOG').values())


@pytest.mark.parametrize('theme', ['editorial','modern','biog'])
def test_env_snippets_cannot_override_theme_owned_codes(theme):
    env = configuration(theme, **obsolete_snippets('BIOG'))
    with TestClient(create_app(environ=env)) as client:
        html = client.get('/biography/elon-musk', headers={'Host':'biog.example'}).text
        assert all(code not in html for code in obsolete_snippets('BIOG').values())
        assert (PUBLISHER in html) == (theme == 'biog')
        assert (ANALYTICS in html) == (theme == 'biog')


def test_biog_codes_never_cross_themes_or_tenants_including_cached_aliases():
    from copy import deepcopy
    env = configuration()
    app = create_app(environ=env)
    app.state.database.for_tenant('people').create(deepcopy(app.state.database.get_by_slug('elon-musk')))
    with TestClient(app) as client:
        for host, enabled in [('biog.example',True), ('people.example',False), ('www.biog.example',True)]:
            first = client.get('/biography/elon-musk',headers={'Host':host})
            html = first.text
            assert first.status_code == 200
            assert (PUBLISHER in html) == enabled
            assert (ANALYTICS in html) == enabled
            cached = client.get('/biography/elon-musk',headers={'Host':host})
            assert cached.headers['X-Page-Cache'] == 'HIT'
            assert cached.content == first.content


@pytest.mark.parametrize('ads', ['false', '0', 'true', 'invalid'])
def test_biog_ads_has_no_environment_gate(ads):
    with TestClient(create_app(environ=configuration(BIOG_ADS_ENABLED=ads))) as client:
        html = client.get('/biography/elon-musk',headers={'Host':'biog.example'}).text
        assert PUBLISHER in html
        for slot in SLOTS:
            assert html.count(f'data-ad-slot="{slot}"') == 1
        assert ANALYTICS in html


def test_biog_uses_original_three_slots_in_corresponding_positions_once():
    with TestClient(create_app(environ=configuration())) as client:
        response = client.get('/biography/elon-musk',headers={'Host':'biog.example'})
        assert response.status_code == 200
        html = response.text
        assert html.count('pagead2.googlesyndication.com/pagead/js/adsbygoogle.js') == 1
        assert html.count('www.googletagmanager.com/gtag/js?id=' + ANALYTICS) == 1
        assert html.index('pagead2.googlesyndication.com') < html.index('</head>')
        assert html.index('www.googletagmanager.com') < html.index('</head>')
        for slot in SLOTS:
            assert html.count(f'data-ad-slot="{slot}"') == 1
        assert html.count('(window.adsbygoogle = window.adsbygoogle || []).push({});') == 3
        assert html.index('data-ad-placement="profile"') < html.index('id="facts-heading"')
        assert html.index('class="biog-prose') < html.index('data-ad-placement="below-content"') < html.index('Help us keep this biography accurate')
        assert html.index('id="related"') < html.index('data-ad-placement="related"') < html.index('data-biography=')
        assert 'data-ad-format="autorelaxed"' in html
        assert 'data-ad-format="link"' not in html


@pytest.mark.parametrize('path', ['/', '/categories', '/category/business', '/search?q=Elon', '/contact', '/biography/missing-person'])
def test_manual_biography_ads_do_not_appear_on_other_pages(path):
    env = configuration()
    with TestClient(create_app(environ=env)) as client:
        html = client.get(path,headers={'Host':'biog.example'}).text
        assert PUBLISHER not in html
        assert 'data-ad-slot=' not in html
        assert ANALYTICS in html


@pytest.mark.parametrize('suffix', ['images','video','timeline'])
def test_biography_media_views_keep_auto_ads_loader_without_manual_detail_slots(suffix):
    with TestClient(create_app(environ=configuration())) as client:
        response = client.get('/biography/elon-musk/' + suffix,headers={'Host':'biog.example'})
        assert response.status_code == 200
        assert response.text.count('pagead2.googlesyndication.com/pagead/js/adsbygoogle.js') == 1
        assert 'data-ad-slot=' not in response.text


def test_biog_multiplex_placement_still_exists_without_related_biographies():
    from copy import deepcopy
    app = create_app(environ=configuration())
    story = deepcopy(app.state.database.get_by_slug('elon-musk'))
    story['related'] = []
    app.state.database.save(story)
    with TestClient(app) as client:
        html = client.get('/biography/elon-musk',headers={'Host':'biog.example'}).text
        assert html.count('data-ad-slot="5498177686"') == 1
        assert 'data-biography=' not in html


def test_ads_txt_matches_live_biog_authorization_and_is_theme_scoped():
    with TestClient(create_app(environ=configuration())) as client:
        for host in ['biog.example','www.biog.example']:
            response = client.get('/ads.txt',headers={'Host':host})
            assert response.status_code == 200
            assert response.headers['content-type'].startswith('text/plain')
            assert response.text.strip() == 'google.com, pub-1958422998024560, DIRECT, f08c47fec0942fa0'
        assert client.get('/ads.txt',headers={'Host':'people.example'}).status_code == 404
        assert client.get('/ads.txt',headers={'Host':'unknown.example'}).status_code == 404


def test_global_and_late_env_switches_cannot_disable_theme_code(monkeypatch):
    app = create_app(environ=configuration(ADS_ENABLED='false', ANALYTICS_ENABLED='false'))
    monkeypatch.setenv('BIOG_ADS_ENABLED','false')
    with TestClient(app) as client:
        html = client.get('/biography/elon-musk',headers={'Host':'biog.example'}).text
        assert PUBLISHER in html and ANALYTICS in html


def test_obsolete_switch_values_are_not_used_or_rendered():
    with TestClient(create_app(environ=configuration(BIOG_ADS_ENABLED='obsolete-value'))) as client:
        html = client.get('/biography/elon-musk',headers={'Host':'biog.example'}).text
        assert PUBLISHER in html
        assert 'obsolete-value' not in html


def test_prefix_defaults_and_cross_site_prefix_collisions():
    assert Tenant(id='default',name='Biog',domains=['biog.example']).integrations_prefix == 'DEFAULT'
    assert Tenant(id='default',name='Biog',domains=['biog.example'],database_env_prefix='BIOG').integrations_prefix == 'BIOG'
    with pytest.raises(ValueError, match='integration'):
        TenantRegistry((Tenant(id='default',name='Biog',domains=['biog.example'],integrations_env_prefix='SHARED'),
                        Tenant(id='people',name='People',domains=['people.example'],integrations_env_prefix='SHARED')))


@pytest.mark.parametrize('cookie', ['_ga=GA1.1.123; _ga_ABC123=GS1.1.123',
                                  '__gads=ID=abc; __gpi=UID=abc; __eoi=ID=abc'])
def test_known_integration_cookies_preserve_public_cache_hits(cookie):
    with TestClient(create_app(environ=configuration())) as client:
        headers = {'Host':'biog.example','Cookie':cookie}
        assert client.get('/',headers=headers).headers['X-Page-Cache'] == 'MISS'
        assert client.get('/',headers=headers).headers['X-Page-Cache'] == 'HIT'
        assert client.get('/',headers={**headers,'Cookie':cookie+'; session=private'}).headers['X-Page-Cache'] == 'BYPASS'


def test_content_cannot_enable_integrations_or_inject_executable_settings():
    from pythoncontent.rendering import templates
    from test_theme_contract import request_for
    html = templates.TemplateResponse(request_for('biog'), 'public_page.html', context={
        'page':{'title':'About','heading':'About','intro':'Introduction','sections':[]},
        'site_integrations':{'ads':{'enabled':True,'head_code':'<script>untrusted_code()</script>'}},
    }).body.decode()
    assert 'untrusted_code()' not in html and PUBLISHER not in html and ANALYTICS in html


@pytest.mark.parametrize('theme,expected', [('biog',True), ('modern',False), ('editorial',False)])
def test_cache_metadata_reflects_theme_provider_presence(theme, expected):
    from dataclasses import FrozenInstanceError, fields
    from pythoncontent.site_integrations import SiteIntegrations
    settings = SiteIntegrations.for_theme(theme)
    assert settings.ads is expected
    assert settings.analytics is expected
    assert {field.name for field in fields(settings)} == {'ads','analytics'}
    with pytest.raises(FrozenInstanceError):
        settings.ads = False


def test_dotenv_keeps_ordinary_interpolation_and_exported_precedence(tmp_path, monkeypatch):
    import os
    from pythoncontent.config import load_environment
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('INTEGRATIONTEST_SOURCE','source-value')
    monkeypatch.setenv('INTEGRATIONTEST_EXPORTED','exported')
    monkeypatch.delenv('INTEGRATIONTEST_FILE',raising=False)
    (tmp_path/'.env.pythoncontent').write_text('INTEGRATIONTEST_FILE=${INTEGRATIONTEST_SOURCE}\nINTEGRATIONTEST_EXPORTED=file\n')
    load_environment()
    assert os.environ['INTEGRATIONTEST_FILE'] == 'source-value'
    assert os.environ['INTEGRATIONTEST_EXPORTED'] == 'exported'


@pytest.mark.parametrize('obsolete_value', ['false', '0', 'true', 'invalid'])
def test_biog_analytics_has_no_environment_gate(obsolete_value):
    with TestClient(create_app(environ=configuration(BIOG_ANALYTICS_ENABLED=obsolete_value))) as client:
        for path in ['/', '/biography/elon-musk', '/search?q=Elon']:
            html = client.get(path, headers={'Host':'biog.example'}).text
            assert html.count('www.googletagmanager.com/gtag/js?id=' + ANALYTICS) == 1
            assert html.index('www.googletagmanager.com') < html.index('</head>')


def test_analytics_cookie_policy_is_derived_from_theme_without_env_toggle():
    application = create_app(environ=configuration())
    assert application.state.site_integrations['default'].analytics
    assert application.state.site_integrations['default'].ads
    assert not application.state.site_integrations['people'].analytics
    assert not application.state.site_integrations['people'].ads
    with TestClient(application) as client:
        headers = {'Host':'biog.example', 'Cookie':'_ga=GA1.1.123'}
        assert client.get('/', headers=headers).headers['X-Page-Cache'] == 'MISS'
        assert client.get('/', headers=headers).headers['X-Page-Cache'] == 'HIT'
        assert client.get('/', headers={'Host':'people.example', 'Cookie':'_ga=GA1.1.123'}).headers['X-Page-Cache'] == 'BYPASS'


def test_ad_cookies_do_not_bypass_biog_cache_or_leak_to_other_themes():
    with TestClient(create_app(environ=configuration())) as client:
        headers = {'Host':'biog.example','Cookie':'__gads=ID=abc; __gpi=UID=abc'}
        assert client.get('/',headers=headers).headers['X-Page-Cache'] == 'MISS'
        assert client.get('/',headers=headers).headers['X-Page-Cache'] == 'HIT'
        assert client.get('/',headers={'Host':'people.example','Cookie':headers['Cookie']}).headers['X-Page-Cache'] == 'BYPASS'
