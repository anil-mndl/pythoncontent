"""Ads/analytics are operator-owned, opt-in, and isolated by site and cache key."""

import json

import pytest
from fastapi.testclient import TestClient

from pythoncontent.main import create_app
from pythoncontent.tenancy import Tenant, TenantRegistry


def configuration(theme='biog', **values):
    tenants = [
        {'id':'default','name':'Biog','domains':['biog.example','www.biog.example'],
         'theme':theme,'integrations_env_prefix':'BIOG'},
        {'id':'people','name':'People','domains':['people.example'],
         'theme':'modern','integrations_env_prefix':'PEOPLE'},
    ]
    return {'DATABASE_BACKEND':'mock','TENANTS':json.dumps(tenants), **values}


def snippets(prefix):
    return {f'{prefix}_ADS_HEAD_CODE':f'<script data-test="{prefix}-ad-head">window.adSite="{prefix}";</script>',
            f'{prefix}_ADS_BODY_CODE':f'<div data-test="{prefix}-ad-body">Advertisement {prefix}</div>',
            f'{prefix}_ANALYTICS_HEAD_CODE':f'<script data-test="{prefix}-analytics-head">window.analyticsSite="{prefix}";</script>',
            f'{prefix}_ANALYTICS_BODY_CODE':f'<noscript data-test="{prefix}-analytics-body">Analytics {prefix}</noscript>'}


def test_disabled_by_default_even_when_codes_are_configured():
    with TestClient(create_app(environ=configuration(**snippets('BIOG')))) as client:
        html = client.get('/', headers={'Host':'biog.example'}).text
        for code in snippets('BIOG').values():
            assert code not in html
        assert 'data-test=' not in html


@pytest.mark.parametrize('theme', ['editorial','modern','biog'])
def test_each_theme_includes_enabled_head_and_body_codes_once(theme):
    values = {**snippets('BIOG'),'BIOG_ADS_ENABLED':'true','BIOG_ANALYTICS_ENABLED':'true'}
    with TestClient(create_app(environ=configuration(theme, **values))) as client:
        response = client.get('/biography/elon-musk', headers={'Host':'biog.example'})
        assert response.status_code == 200
        html = response.text
        for code in snippets('BIOG').values():
            assert html.count(code) == 1
        assert html.index('BIOG-ad-head') < html.index('</head>')
        assert html.index('BIOG-analytics-head') < html.index('</head>')
        assert html.index('</main>') < html.index('BIOG-ad-body') < html.index('</body>')
        assert html.index('<body') < html.index('BIOG-analytics-body') < html.index('</body>')
        cached = client.get('/biography/elon-musk', headers={'Host':'biog.example'})
        assert cached.headers['X-Page-Cache'] == 'HIT'
        assert cached.content == response.content


def test_codes_never_cross_domains_including_cached_pages_and_aliases():
    values = {**snippets('BIOG'), **snippets('PEOPLE')}
    for prefix in ('BIOG','PEOPLE'):
        values.update({f'{prefix}_ADS_ENABLED':'true',f'{prefix}_ANALYTICS_ENABLED':'true'})
    with TestClient(create_app(environ=configuration(**values))) as client:
        for host, own, foreign in [('biog.example','BIOG','PEOPLE'),('people.example','PEOPLE','BIOG'),
                                   ('www.biog.example','BIOG','PEOPLE')]:
            for _ in range(2):
                html = client.get('/',headers={'Host':host}).text
                assert all(code in html for code in snippets(own).values())
                assert all(code not in html for code in snippets(foreign).values())


@pytest.mark.parametrize('enabled', ['ADS', 'ANALYTICS'])
def test_ads_and_analytics_can_be_enabled_independently(enabled):
    values = {**snippets('BIOG'), f'BIOG_{enabled}_ENABLED':'true'}
    with TestClient(create_app(environ=configuration(**values))) as client:
        html = client.get('/',headers={'Host':'biog.example'}).text
        for key, code in snippets('BIOG').items():
            assert (code in html) == key.startswith('BIOG_' + enabled + '_')


def test_configuration_is_loaded_at_startup_and_global_codes_are_not_fallback(monkeypatch):
    application = create_app(environ=configuration(ADS_ENABLED='true', ANALYTICS_ENABLED='true', **snippets('GLOBAL')))
    monkeypatch.setenv('BIOG_ADS_ENABLED','true')
    monkeypatch.setenv('BIOG_ADS_HEAD_CODE','<script data-test="late">late()</script>')
    with TestClient(application) as client:
        html = client.get('/',headers={'Host':'biog.example'}).text
        assert 'data-test=' not in html


@pytest.mark.parametrize('integration', ['ADS','ANALYTICS'])
def test_enabled_integration_requires_its_own_code(integration):
    with pytest.raises(ValueError, match='BIOG_' + integration):
        create_app(environ=configuration(**{f'BIOG_{integration}_ENABLED':'true'}))


def test_bad_toggle_does_not_echo_its_value():
    with pytest.raises(ValueError) as error:
        create_app(environ=configuration(BIOG_ADS_ENABLED='private-configuration-value'))
    assert 'BIOG_ADS_ENABLED' in str(error.value)
    assert 'private-configuration-value' not in str(error.value)


def test_prefix_defaults_and_cross_site_prefix_collisions():
    assert Tenant(id='default',name='Biog',domains=['biog.example']).integrations_prefix == 'DEFAULT'
    assert Tenant(id='default',name='Biog',domains=['biog.example'],database_env_prefix='BIOG').integrations_prefix == 'BIOG'
    with pytest.raises(ValueError, match='integration'):
        TenantRegistry((
            Tenant(id='default',name='Biog',domains=['biog.example'],integrations_env_prefix='SHARED'),
            Tenant(id='people',name='People',domains=['people.example'],integrations_env_prefix='SHARED'),
        ))


@pytest.mark.parametrize('integration,cookie', [
    ('ANALYTICS','_ga=GA1.1.123; _ga_ABC123=GS1.1.123'),
    ('ADS','__gads=ID=abc; __gpi=UID=abc; __eoi=ID=abc'),
])
def test_known_integration_cookies_preserve_public_cache_hits(integration, cookie):
    values = {**snippets('BIOG'), f'BIOG_{integration}_ENABLED':'true'}
    with TestClient(create_app(environ=configuration(**values))) as client:
        headers = {'Host':'biog.example','Cookie':cookie}
        first = client.get('/', headers=headers)
        assert first.headers['X-Page-Cache'] == 'MISS'
        assert client.get('/',headers=headers).headers['X-Page-Cache'] == 'HIT'
        assert client.get('/',headers={**headers,'Cookie':cookie+'; session=private'}).headers['X-Page-Cache'] == 'BYPASS'


def test_content_cannot_enable_integrations_or_inject_executable_settings():
    from pythoncontent.rendering import templates
    from test_theme_contract import request_for
    html = templates.TemplateResponse(request_for('biog'), 'public_page.html', context={
        'page':{'title':'About','heading':'About','intro':'Introduction','sections':[]},
        'site_integrations':{'ads':{'enabled':True,'head_code':'<script>untrusted_code()</script>'}},
    }).body.decode()
    assert 'untrusted_code()' not in html


@pytest.mark.parametrize('value', ['false','0','off','no',''])
def test_false_toggle_values_do_not_enable_tracking(value):
    from pythoncontent.site_integrations import SiteIntegrations
    assert not SiteIntegrations.from_environment('BIOG', {'BIOG_ADS_ENABLED':value}).ads.enabled


def test_executable_code_is_bounded_frozen_and_hidden_from_repr():
    from dataclasses import FrozenInstanceError
    from pythoncontent.site_integrations import MAX_CODE_BYTES, SiteIntegrations
    settings = SiteIntegrations.from_environment('BIOG', {
        'BIOG_ANALYTICS_ENABLED':'true','BIOG_ANALYTICS_HEAD_CODE':'<script>private-config()</script>',
    })
    assert 'private-config' not in repr(settings)
    with pytest.raises(FrozenInstanceError):
        settings.analytics.enabled = False
    with pytest.raises(ValueError, match='BIOG_ADS_BODY_CODE'):
        SiteIntegrations.from_environment('BIOG', {'BIOG_ADS_BODY_CODE':'x' * (MAX_CODE_BYTES + 1)})


def test_dotenv_code_preserves_javascript_template_literals_without_expanding_secrets(tmp_path, monkeypatch):
    import os
    from pythoncontent.config import load_environment
    monkeypatch.chdir(tmp_path)
    key = 'INTEGRATIONTEST_ANALYTICS_HEAD_CODE'
    monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv('INTEGRATIONTEST_INTERPOLATED', raising=False)
    monkeypatch.setenv('INTEGRATIONTEST_PRIVATE', 'must-stay-private')
    code = '<script>window.label = `view-${INTEGRATIONTEST_PRIVATE}`;</script>'
    (tmp_path / '.env.pythoncontent').write_text(
        f"{key}='{code}'\nINTEGRATIONTEST_INTERPOLATED=${{INTEGRATIONTEST_PRIVATE}}\n")
    load_environment()
    assert os.environ[key] == code
    assert 'must-stay-private' not in os.environ[key]
    # Other settings keep the project's existing interpolation behavior.
    assert os.environ['INTEGRATIONTEST_INTERPOLATED'] == 'must-stay-private'


def test_exported_code_takes_precedence_over_dotenv(tmp_path, monkeypatch):
    import os
    from pythoncontent.config import load_environment
    monkeypatch.chdir(tmp_path)
    key = 'INTEGRATIONTEST_ADS_BODY_CODE'
    monkeypatch.setenv(key, '<div>Exported ${literal}</div>')
    (tmp_path / '.env.pythoncontent').write_text(f"{key}='<div>File value</div>'\n")
    load_environment()
    assert os.environ[key] == '<div>Exported ${literal}</div>'
