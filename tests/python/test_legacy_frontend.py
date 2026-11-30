"""Cutover compatibility uses public repository projections and isolated sites."""

from copy import deepcopy
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

from pythoncontent.database import MockDatabase
from pythoncontent.main import create_app
from pythoncontent.mock_data import sample_documents
from pythoncontent.tenancy import TenantRegistry


@pytest.fixture
def legacy_site():
    tenants = TenantRegistry.from_json('[{"id":"default","name":"Alpha","domains":["testserver","alpha.test"]},'
                                       '{"id":"beta","name":"Beta","domains":["beta.test"]}]')
    application = create_app(tenants=tenants, environ={'DATABASE_BACKEND': 'mock'})
    application.state.database = MockDatabase(documents=sample_documents())
    with TestClient(application, follow_redirects=False) as client:
        yield client, application.state.database


@pytest.mark.parametrize('query,expected', [
    ('s=Stevie+Wonder&page=2&category=Music&sort=name_desc',
     {'q': ['Stevie Wonder'], 'page': ['2'], 'category': ['Music'], 'sort': ['name_desc']}),
    ('s=AC%2FDC+%26+Beyonc%C3%A9%3F', {'q': ['AC/DC & Beyoncé?']}),
    ('s=old&q=current&page=3', {'q': ['current'], 'page': ['3']}),
    ('q=&s=old&category=', {'q': [''], 'category': ['']}),
    ('q=Stevie&page=2&sort=name_desc', {'q': ['Stevie'], 'page': ['2'], 'sort': ['name_desc']}),
    ('', {}),
])
def test_legacy_search_translates_s_and_preserves_query_semantics(legacy_site, query, expected):
    client, _ = legacy_site
    response = client.get('/search/results' + ('?' + query if query else ''))
    assert response.status_code == 301
    location = urlsplit(response.headers['location'])
    assert location.path == '/search'
    assert not location.netloc and not location.fragment
    assert parse_qs(location.query, keep_blank_values=True) == expected


@pytest.mark.parametrize('suffix,target', [('gallery', '/images'), ('books', ''), ('movies', '')])
def test_legacy_biography_redirects_to_existing_content(legacy_site, suffix, target):
    client, _ = legacy_site
    response = client.get('/biography/elon-musk/' + suffix)
    assert response.status_code == 301
    assert response.headers['location'] == '/biography/elon-musk' + target
    assert client.get('/biography/missing/' + suffix).status_code == 404


def test_legacy_biography_redirects_do_not_claim_other_pages_or_other_tenants(legacy_site):
    client, _ = legacy_site
    assert client.get('/biography/elon-musk/video').status_code == 200
    assert client.get('/biography/elon-musk/timeline').status_code == 200
    assert client.get('/biography/elon-musk/unknown').status_code == 404
    assert client.get('/biography/elon-musk/books', headers={'host': 'beta.test'}).status_code == 404
    assert client.get('/biography/%3Fexternal.example/books').status_code == 404


def test_coronavirus_collection_uses_only_original_status_tags_and_exact_title(legacy_site):
    client, database = legacy_site
    for number, status in enumerate(['diagnosed', 'recovered', 'deceased']):
        source = deepcopy(next(iter(sample_documents().values())))
        source.update(slug='coronavirus-' + status, name='Person ' + status)
        source['tags'] = [{'slug': 'coronavirus-status-' + status, 'label': 'Status'}]
        if number == 0:
            source['tags'].append({'slug': 'coronavirus-status-recovered', 'label': 'Recovered'})
        database.create(source)
    response = client.get('/static/coronavirus')
    assert response.status_code == 200
    assert response.headers['x-robots-tag'] == 'noindex, follow'
    assert 'Celebrities Identified with Coronavirus' in response.text
    assert response.text.count('data-biography=') == 3
    assert 'data-biography="Elon Musk"' not in response.text
    for status in ['diagnosed', 'recovered', 'deceased']:
        assert f'data-biography="Person {status}"' in response.text


def test_coronavirus_empty_collection_is_friendly_and_host_scoped(legacy_site):
    client, _ = legacy_site
    response = client.get('/static/coronavirus', headers={'host': 'beta.test'})
    assert response.status_code == 200
    assert response.headers['x-robots-tag'] == 'noindex, follow'
    assert 'Celebrities Identified with Coronavirus' in response.text
    assert 'No biographies' in response.text
    assert 'data-biography=' not in response.text
    assert client.get('/static/coronavirus?page=2').status_code == 404
    assert client.get('/static/coronavirus?page=0').status_code == 422


def test_coronavirus_collection_keeps_sort_pagination_and_escapes_names(legacy_site):
    client, database = legacy_site
    for number in range(8):
        source = deepcopy(next(iter(sample_documents().values())))
        source.update(slug=f'collection-{number}', name=f'Person {number} <script>')
        source['tags'] = [{'slug': 'coronavirus-status-diagnosed', 'label': 'Diagnosed'}]
        database.create(source)
    response = client.get('/static/coronavirus?sort=name_desc&page=2')
    assert response.status_code == 200
    assert 'data-biography="Person 1 &lt;script&gt;"' in response.text
    assert '<script>' not in response.text
    assert 'sort=name_desc' in response.text
    assert client.get('/static/coronavirus?sort=bad').status_code == 422


def sitemap_urls(response):
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('application/xml')
    root = ElementTree.fromstring(response.content)
    assert root.tag == '{http://www.sitemaps.org/schemas/sitemap/0.9}urlset'
    return [element.text for element in root.findall('{*}url/{*}loc')]


def test_sitemap_lists_public_content_and_canonical_policy_paths(legacy_site):
    client, database = legacy_site
    from pythoncontent.legacy_documents import convert_legacy
    documents = convert_legacy({'content': [
        dict(id=1, type='static', seoUrl='terms-of-use', title='Terms', published=1),
        dict(id=2, type='static', seoUrl='privacy-policy', title='Privacy', published=1),
        dict(id=3, type='article', seoUrl='news-story', title='News', published=1),
        dict(id=4, type='biography', seoUrl='draft-secret', title='Draft', published=0),
        dict(id=5, type='biography', seoUrl='deleted-secret', title='Deleted', published=1,
             deleted_at='2020-01-01'),
    ]}).documents
    for document in documents:
        database.create_content(document)
    urls = sitemap_urls(client.get('/sitemap.xml'))
    assert 'http://testserver/biography/elon-musk' in urls
    assert 'http://testserver/article/news-story' in urls
    assert 'http://testserver/static/terms-of-use' in urls
    assert 'http://testserver/static/privacy-policy' in urls
    assert len(urls) == len(set(urls))
    assert not any('/article/terms-of-use' in url or '/article/privacy-policy' in url for url in urls)
    assert not any('secret' in url or '/api/' in url or '/admin' in url or '/media/' in url for url in urls)


def test_sitemap_reads_public_repository_contract_and_safely_encodes_urls(legacy_site, monkeypatch):
    client, database = legacy_site
    calls = []
    def public_records(kind=None):
        calls.append(kind)
        return [{'kind': 'article', 'slug': 'public&<story>', 'updated': {'date': '2025-02-03'}}]
    monkeypatch.setattr(database, 'list_content', public_records)
    database.documents[uuid4()] = {'kind': 'article', 'slug': 'private-source'}
    response = client.get('/sitemap.xml')
    urls = sitemap_urls(response)
    assert calls == [None]
    assert 'http://testserver/article/public%26%3Cstory%3E' in urls
    assert 'private-source' not in response.text
    assert '<story>' not in response.text
    assert '2025-02-03' in response.text


def test_sitemaps_and_robots_are_isolated_by_host_and_use_request_scheme(legacy_site):
    client, database = legacy_site
    source = deepcopy(next(iter(sample_documents().values())))
    source.update(slug='beta-person', name='Beta Person')
    database.for_tenant('beta').create(source)
    alpha = sitemap_urls(client.get('https://alpha.test/sitemap.xml'))
    beta = sitemap_urls(client.get('https://beta.test/sitemap.xml'))
    assert all(url.startswith('https://alpha.test/') for url in alpha)
    assert all(url.startswith('https://beta.test/') for url in beta)
    assert 'https://beta.test/biography/beta-person' in beta
    assert not any('beta-person' in url for url in alpha)
    assert not any('elon-musk' in url for url in beta)
    robots = client.get('https://beta.test/robots.txt')
    assert robots.status_code == 200
    assert robots.headers['content-type'].startswith('text/plain')
    assert 'User-agent: *' in robots.text
    assert 'Sitemap: https://beta.test/sitemap.xml' in robots.text
    assert 'alpha.test' not in robots.text
    assert client.get('/sitemap.xml', headers={'host': 'unconfigured.test'}).status_code == 404


def test_sitemap_legacy_alias_is_permanent(legacy_site):
    client, _ = legacy_site
    response = client.get('/sitemap')
    assert response.status_code == 301
    assert response.headers['location'] == '/sitemap.xml'


@pytest.mark.parametrize('key,value,text', [
    ('occupations', 'television_actor', 'Television actor'),
    ('citizenship', 'united_states_of_america', 'United States of America'),
    ('age', '53_yrs', '53 yrs'),
    ('birth_place', 'bogota', 'Bogotá'),
    ('birth_place', 'houston_tx', 'Houston, TX'),
    ('birth_place', 'idar_oberstein', 'Idar-Oberstein'),
    ('birth_place', 'manakin_sabot', 'Manakin-Sabot'),
    ('birth_place', 'nanakuli', 'Nānākuli'),
    ('birth_place', 'princes_palace_of_monaco', "Prince's Palace of Monaco"),
    ('birth_place', 'rheinfelden_baden', 'Rheinfelden (Baden)'),
    ('birth_place', 'st_louis', 'St. Louis'),
    ('birth_place', 'washington_dc', 'Washington, D.C.'),
    ('citizenship', '4_4_0', '4-4-0'),
    ('gender', 'non_binary', 'Non-binary'),
    ('occupations', 'anti_vaccine_activist', 'Anti-vaccine activist'),
    ('occupations', 'childrens_writer', "Children's writer"),
    ('occupations', 'make_up_artist', 'Make-up artist'),
    ('occupations', 'multi_instrumentalist', 'Multi-instrumentalist'),
    ('occupations', 'non_fiction_writer', 'Non-fiction writer'),
    ('occupations', 'singer_songwriter', 'Singer-songwriter'),
    ('occupations', 'stand_up_comedian', 'Stand-up comedian'),
    ('residence', 'embassy_of_ecuador_london', 'Embassy of Ecuador, London'),
    ('residence', 'mar_a_lago', 'Mar-a-Lago'),
    ('residence', 'st_jamess_palace', "St James's Palace"),
    ('residence', 'washington_dc', 'Washington, D.C.'),
    ('residence', 'winston_salem', 'Winston-Salem'),
])
def test_legacy_fact_values_redirect_to_exact_canonical_slug(legacy_site, key, value, text):
    from pythoncontent.catalog import category_slug
    client, database = legacy_site
    source = deepcopy(next(iter(sample_documents().values())))
    source['facts'] = [{'label': key.title(), 'key': key, 'value': text}]
    database.save(source)
    response = client.get(f'/bio/{key}/{value}?page=2&sort=name_desc')
    assert response.status_code == 301
    location = urlsplit(response.headers['location'])
    assert location.path == f'/bio/{key}/{category_slug(text)}'
    assert parse_qs(location.query) == {'page': ['2'], 'sort': ['name_desc']}
    canonical = client.get(location.path)
    assert canonical.status_code == 200
    assert 'data-biography=' in canonical.text


def test_legacy_fact_wrapper_keeps_canonical_values_and_unknowns(legacy_site):
    client, _ = legacy_site
    assert client.get('/bio/occupations/entrepreneur').status_code == 200
    assert client.get('/bio/occupations/never_an_occupation').status_code == 404
    assert client.get('/bio/private/secret').status_code == 404
    assert client.get('/bio/occupations/entrepreneur?page=0').status_code == 422
