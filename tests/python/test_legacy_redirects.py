"""Permanent old URL aliases resolve only within their site's public catalog."""

from contextlib import nullcontext
from copy import deepcopy
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from pythoncontent.catalog import category_slug
from pythoncontent.legacy_database import LegacyPostgresDatabase
from pythoncontent.main import create_app
from pythoncontent.mock_data import sample_documents
from pythoncontent.tenancy import TenantRegistry
from test_legacy_frontend import legacy_site
from test_legacy_database import source


@pytest.fixture
def native_site():
    rows = {'content': [], 'version': [], 'attribute': [], 'attributekey': [],
            'image': [], 'tag': [], 'content_tag': []}
    for identifier, name, slug in [
        (10, 'Businessperson', 'businessman'),
        (11, 'Public relations executive', 'public-relations-executive'),
        (12, '\u200eRadio Personality', '\u200eradio-personality'),
    ]:
        rows['content'].extend([
            dict(id=identifier, type='category', title=name, seoUrl=slug, published=1),
            dict(id=identifier + 100, type='biography', title=f'Person {identifier}',
                 seoUrl=f'person-{identifier}', content_category_id=identifier, published=1),
        ])
    class SourceRepository(LegacyPostgresDatabase):
        def _read(self, session):
            return deepcopy(rows) if self.tenant_id == 'default' else {key: [] for key in rows}
    repository = SourceRepository(nullcontext)
    tenants = TenantRegistry.from_json('[{"id":"default","name":"Alpha","domains":["testserver"]},'
                                       '{"id":"beta","name":"Beta","domains":["beta.test"]}]')
    app = create_app(tenants=tenants, environ={'DATABASE_BACKEND': 'mock'})
    app.state.database = repository
    try:
        with TestClient(app, follow_redirects=False) as client:
            yield client, rows, repository
    finally:
        repository.close_public_cache()


@pytest.mark.parametrize('old,label', [
    ('businessman', 'Businessperson'),
    ('public-relations-executive', 'Public relations executive'),
    ('\u200eradio-personality', '\u200eRadio Personality'),
])
def test_native_category_saved_urls_redirect_and_preserve_raw_query(native_site, old, label):
    client, _, _ = native_site
    query = 'page=1&sort=name_desc&tracking=a%2Fb&tracking=x+y'
    canonical = '/category/' + category_slug(label)
    response = client.get('/category/' + quote(old, safe='') + '?' + query)
    assert response.status_code == 301
    assert response.headers['location'] == canonical + '?' + query
    target = client.get(response.headers['location'])
    assert target.status_code == 200
    assert 'data-biography=' in target.text
    assert client.get(canonical).status_code == 200


def test_native_category_aliases_do_not_redirect_unknowns_private_or_other_sites(native_site):
    client, rows, _ = native_site
    rows['content'].extend([
        dict(id=20, type='category', title='Private category', seoUrl='private-category', published=1),
        dict(id=120, type='biography', title='Private Person', seoUrl='private-person',
             content_category_id=20, published=0),
        dict(id=21, type='category', title='Deleted category', seoUrl='deleted-category',
             published=1, deleted_at='2020-01-01'),
        dict(id=121, type='biography', title='Public Person', seoUrl='public-person',
             content_category_id=21, published=1),
    ])
    assert client.get('/category/businessman', headers={'host': 'beta.test'}).status_code == 404
    for slug in ['missing', 'private-category', 'deleted-category']:
        assert client.get('/category/' + slug).status_code == 404


def test_native_category_canonical_url_takes_precedence_over_alias(native_site):
    client, rows, _ = native_site
    rows['content'].extend([
        dict(id=30, type='category', title='Businessman', seoUrl='original-category', published=1),
        dict(id=130, type='biography', title='Canonical Person', seoUrl='canonical-person',
             content_category_id=30, published=1),
    ])
    response = client.get('/category/businessman')
    assert response.status_code == 200
    assert 'data-biography="Canonical Person"' in response.text


def test_ambiguous_native_category_alias_does_not_choose_an_arbitrary_category(native_site):
    client, rows, _ = native_site
    rows['content'].extend([
        dict(id=30, type='category', title='Different Category', seoUrl='businessman', published=1),
        dict(id=130, type='biography', title='Different Person', seoUrl='different-person',
             content_category_id=30, published=1),
    ])
    assert client.get('/category/businessman').status_code == 404


def test_fact_redirect_preserves_raw_query_and_site_boundary(legacy_site):
    client, database = legacy_site
    story = deepcopy(next(iter(sample_documents().values())))
    story['facts'] = [{'key': 'occupations', 'label': 'Occupations', 'value': 'Singer-songwriter'}]
    database.save(story)
    path = '/bio/occupations/singer_songwriter'
    query = 'page=1&sort=name_desc&tracking=a%2Fb&tracking=x+y'
    response = client.get(path + '?' + query)
    assert response.status_code == 301
    assert response.headers['location'] == '/bio/occupations/' + category_slug('Singer-songwriter') + '?' + query
    assert client.get(response.headers['location']).status_code == 200
    assert client.get(path, headers={'host': 'beta.test'}).status_code == 404


def test_ambiguous_fact_alias_does_not_choose_an_arbitrary_value(legacy_site):
    client, database = legacy_site
    story = deepcopy(next(iter(sample_documents().values())))
    story['facts'] = [{'key': 'occupations', 'label': 'Occupations',
                       'values': ["Children's writer", 'Childrens writer']}]
    database.save(story)
    assert client.get('/bio/occupations/childrens_writer').status_code == 404
    for value in story['facts'][0]['values']:
        assert client.get('/bio/occupations/' + category_slug(value)).status_code == 200


def test_canonical_fact_url_takes_precedence_over_legacy_alias(legacy_site):
    client, database = legacy_site
    story = deepcopy(next(iter(sample_documents().values())))
    story['facts'] = [{'key': 'occupations', 'label': 'Occupations', 'values': ['Writer', 'writer']}]
    database.save(story)
    assert client.get('/bio/occupations/writer').status_code == 200


def test_prepared_aliases_refresh_after_committed_content_edit(source):
    from pythoncontent.content_versions import document_etag
    from pythoncontent.mock_data import BIOGRAPHIES
    _, factory, _ = source
    repository = LegacyPostgresDatabase(factory)
    story = deepcopy(BIOGRAPHIES[0])
    story['facts'] = [{'key': 'occupations', 'label': 'Occupations', 'value': 'Singer-songwriter'}]
    try:
        repository.create_content(story)
        assert repository.for_public_request().get_fact_alias('occupations', 'singer_songwriter') == category_slug('Singer-songwriter')
        changed = deepcopy(story)
        changed['facts'][0]['value'] = 'Stand-up comedian'
        repository.for_request().replace_content('biography', story['slug'], changed, document_etag(story))
        fresh = repository.for_public_request()
        assert fresh.get_fact_alias('occupations', 'singer_songwriter') is None
        assert fresh.get_fact_alias('occupations', 'stand_up_comedian') == category_slug('Stand-up comedian')
    finally:
        repository.close_public_cache()


def test_prepared_category_alias_is_removed_when_last_biography_changes_category(source):
    from sqlalchemy import insert, update
    from pythoncontent.content_versions import document_etag
    engine, factory, tables = source
    with engine.begin() as connection:
        connection.execute(insert(tables['content']), dict(id=20, type='category',
                           title='Businessperson', seoUrl='businessman', published=1))
        connection.execute(update(tables['content']).where(tables['content'].c.id == 1)
                           .values(content_category_id=20))
    repository = LegacyPostgresDatabase(factory)
    try:
        assert repository.for_public_request().get_category_alias('businessman') == 'businessperson'
        story = repository.for_request().get_by_slug('old-person')
        repository.for_request().replace_content('biography', 'old-person',
                                                dict(story, category='New Category'), document_etag(story))
        assert repository.for_public_request().get_category_alias('businessman') is None
    finally:
        repository.close_public_cache()


@pytest.mark.parametrize('text,expected', [
    ('Łódź', 'lodz'), ('Øresund', 'oresund'), ('Straße', 'strasse'),
    ('Ærøskøbing', 'aeroskobing'), ('Москва', 'moskva'), ('Αθήνα', 'aohna'),
    ('A___B--C', 'a_b_c'), ('A & B', 'a_b'), ('🍰', ''), ('Beyoncé', 'beyonce'),
])
def test_slug_conversion_matches_archived_laravel_reference(text, expected):
    from pythoncontent.legacy_urls import legacy_fact_slug
    assert legacy_fact_slug(text) == expected
