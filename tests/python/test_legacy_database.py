"""The API edits the original Laravel rows, without document storage."""
from copy import deepcopy
from datetime import datetime
import importlib

import pytest
from sqlalchemy import Column, Date, DateTime, Integer, MetaData, String, Table, Text, create_engine, event, insert, select, update
from sqlalchemy.orm import sessionmaker

from pythoncontent.content_schema import validated_document
from pythoncontent.content_versions import ContentAlreadyExists, ContentNotFound, ContentPreconditionFailed, document_etag
from pythoncontent.mock_data import BIOGRAPHIES, sample_type_documents


def repository(factory, **kwargs):
    try:
        cls = importlib.import_module('pythoncontent.legacy_database').LegacyPostgresDatabase
    except ModuleNotFoundError:
        raise AssertionError('The direct relational repository must exist') from None
    return cls(factory, **kwargs)


@pytest.fixture
def source():
    engine = create_engine('sqlite://')
    metadata = MetaData()
    specs = {
        'content': [('seoUrl', String(255)), ('type', String(45)), ('title', String(255)), ('keywords', Text), ('published', Integer), ('deleted_at', DateTime), ('version_id', Integer), ('content_category_id', Integer), ('content_parent_id', Integer), ('image_id', Integer), ('lastModified', Date), ('timelineDate', Date), ('created', DateTime), ('user_id', Integer)],
        'version': [('content_id', Integer), ('status', Integer), ('summary', Text), ('detail', Text), ('markdown', Text), ('created', DateTime), ('createdby_user_id', Integer)],
        'attributekey': [('uniqueKey', String(100)), ('displayText', String(255)), ('public', Integer), ('deleted_at', DateTime)],
        'attribute': [('content_id', Integer), ('attributekey_id', Integer), ('link_content_id', Integer), ('value', Text), ('source', Text), ('published', Integer), ('removed', Integer), ('flag', Integer), ('created', DateTime)],
        'image': [('content_id', Integer), ('fileLocation', String(255)), ('s3Url', Text), ('remoteUrl', Text), ('title', Text), ('caption', Text), ('published', Integer), ('created', DateTime)],
        'tag': [('seoUrl', String(255)), ('title', Text), ('published', Integer)],
    }
    tables = {name: Table(name, metadata, Column('id', Integer, primary_key=True), *(Column(key, type_) for key, type_ in fields)) for name, fields in specs.items()}
    tables['content_tag'] = Table('content_tag', metadata, Column('content_id', Integer, primary_key=True), Column('tag_id', Integer, primary_key=True))
    metadata.create_all(engine)
    factory = sessionmaker(engine)
    with engine.begin() as connection:
        connection.execute(insert(tables['content']), dict(id=1, seoUrl='old-person', type='biography', title='Old Person', published=1, version_id=1))
        connection.execute(insert(tables['version']), dict(id=1, content_id=1, status=1, summary='Original summary', detail='<p>Original body.</p>', created=datetime(2020, 1, 1)))
    return engine, factory, tables


def test_reads_original_rows_latest_approved_and_live_changes(source):
    engine, factory, tables = source
    db = repository(factory)
    assert db.backend == 'postgres' and db.session_factory is factory
    assert db.get_by_slug('old-person')['summary'] == 'Original summary'
    with engine.begin() as connection:
        connection.execute(insert(tables['version']), [dict(id=2, content_id=1, status=1, summary='Newest approved', detail='<p>Published.</p>', created=datetime(2021, 1, 1)), dict(id=3, content_id=1, status=0, summary='Draft private', detail='<p>Draft.</p>', created=datetime(2022, 1, 1))])
        connection.execute(update(tables['content']).values(version_id=3, title='Changed title'))
    current = db.get_by_slug('old-person')
    assert current['name'] == 'Changed title'
    assert current['summary'] == 'Newest approved'
    assert current['sections'][0]['paragraphs'] == ['Published.']
    assert db.for_tenant('people').get_by_slug('old-person') == current
    assert db.get_alias('/biography/old-person') == {'kind': 'biography', 'slug': 'old-person'}
    assert db.ping()


@pytest.mark.parametrize('payload', [deepcopy(BIOGRAPHIES[0]), *sample_type_documents().values()])
def test_all_typed_fields_roundtrip_in_native_schema_without_document_tables(source, payload):
    engine, factory, tables = source
    db = repository(factory)
    payload = deepcopy(payload)
    payload['images'] = [{'id': 'portrait-custom', 'image': {'kind': 's3', 'key': 'photos/example.jpg', 'alt': 'Portrait', 'variants': {'card': 'photos/card.jpg'}}, 'width': 123, 'height': 456, 'caption': 'Caption'}]
    payload['tags'] = [{'slug': 'creative', 'label': 'Creative'}]
    payload = validated_document(payload)
    assert db.create_content(payload) == payload
    assert repository(factory).get_content(payload['kind'], payload['slug']) == payload
    with engine.connect() as connection:
        native = connection.execute(select(tables['content']).where(tables['content'].c.seoUrl == payload['slug'])).mappings().one()
        assert native['title'] == payload.get('name', payload.get('title'))
        version = connection.execute(select(tables['version']).where(tables['version'].c.id == native['version_id'])).mappings().one()
        assert version['summary'] == payload['summary'] and '<p>' in version['detail']
        assert not version['markdown']
        assert connection.execute(select(tables['image']).where(tables['image'].c.content_id == native['id'])).first()
        assert connection.execute(select(tables['content_tag']).where(tables['content_tag'].c.content_id == native['id'])).first()
        keys = connection.execute(select(tables['attributekey'])).mappings().all()
        assert any(key['public'] == 0 for key in keys)
    replacement = deepcopy(payload)
    replacement['summary'] = 'Replaced summary'
    db.replace_content(payload['kind'], payload['slug'], replacement, document_etag(payload))
    assert repository(factory).get_content(payload['kind'], payload['slug']) == replacement
    with pytest.raises(ContentPreconditionFailed):
        db.delete_content(payload['kind'], payload['slug'], document_etag(payload))
    db.delete_content(payload['kind'], payload['slug'], document_etag(replacement))
    assert db.get_content(payload['kind'], payload['slug']) is None


def test_native_edits_after_api_write_are_visible_and_invalidate_etag(source):
    engine, factory, tables = source
    db = repository(factory)
    payload = deepcopy(BIOGRAPHIES[0])
    db.create_content(payload)
    with engine.begin() as connection:
        native = connection.execute(select(tables['content']).where(tables['content'].c.seoUrl == payload['slug'])).mappings().one()
        connection.execute(update(tables['content']).where(tables['content'].c.id == native['id']).values(title='Laravel edit'))
        connection.execute(update(tables['version']).where(tables['version'].c.id == native['version_id']).values(summary='Laravel summary', detail='<h2>New section</h2><p>Laravel body.</p>'))
        public_key = connection.execute(select(tables['attributekey'].c.id).where(tables['attributekey'].c.public == 1)).scalars().first()
        if public_key:
            connection.execute(update(tables['attribute']).where(tables['attribute'].c.content_id == native['id'], tables['attribute'].c.attributekey_id == public_key).values(value='Laravel fact'))
    current = db.get_by_slug(payload['slug'])
    assert current['name'] == 'Laravel edit' and current['summary'] == 'Laravel summary'
    assert current['sections'][0]['paragraphs'] == ['Laravel body.']
    assert 'Laravel fact' in str(current['facts'])
    with pytest.raises(ContentPreconditionFailed):
        db.replace(payload['slug'], payload, document_etag(payload))


def test_batch_import_atomic_duplicate_and_catalog_compatibility(source):
    engine, factory, tables = source
    db = repository(factory)
    payload = deepcopy(BIOGRAPHIES[0])
    with pytest.raises(ContentAlreadyExists):
        db.import_contents([payload, payload])
    assert db.get_by_slug(payload['slug']) is None
    db.import_contents([payload])
    assert len(db.list_documents()) == 2
    assert db.browse(query=payload['name']).total == 1
    assert sum(category.count for category in db.category_counts()) == 2
    assert db.list_content_summaries(query=payload['name'])['total'] == 1
    db.save(dict(payload, summary='Saved summary'))
    assert db.get_by_slug(payload['slug'])['summary'] == 'Saved summary'
    with pytest.raises(ContentNotFound):
        db.delete_content('biography', 'missing', 'missing')
    with pytest.raises(ValueError):
        repository(factory, table_prefix='content;DROP ')


def test_fresh_requests_query_each_time_and_return_owned_results(source):
    engine, factory, tables = source
    db = repository(factory)
    request = db.for_request()
    assert request.get_by_slug('old-person')['name'] == 'Old Person'
    with engine.begin() as connection:
        connection.execute(update(tables['content']).where(tables['content'].c.id == 1).values(title='External request edit'))
    assert request.get_by_slug('old-person')['name'] == 'External request edit'
    assert db.for_request().get_by_slug('old-person')['name'] == 'External request edit'
    payload = deepcopy(BIOGRAPHIES[0])
    request.create_content(payload)
    assert request.get_by_slug(payload['slug']) == payload
    returned = request.get_by_slug(payload['slug'])
    returned['summary'] = 'Caller mutation'
    assert request.get_by_slug(payload['slug'])['summary'] == payload['summary']


def test_external_transaction_rollback_owns_import_and_skip_existing_preserves_edits(source):
    engine, factory, tables = source
    db = repository(factory)
    payload = deepcopy(BIOGRAPHIES[0])
    with pytest.raises(RuntimeError):
        with engine.begin() as connection:
            assert db.import_contents([payload], connection=connection) == 1
            assert connection.execute(select(tables['content']).where(tables['content'].c.seoUrl == payload['slug'])).first()
            raise RuntimeError('migration failed')
    assert db.get_by_slug(payload['slug']) is None
    db.create_content(payload)
    changed = dict(payload, summary='Keep the editor change')
    db.replace(payload['slug'], changed, document_etag(payload))
    assert db.import_contents([payload], skip_existing=True) == 0
    assert db.get_by_slug(payload['slug']) == changed


def test_long_api_text_kept_exact_with_bounded_original_columns(source):
    engine, factory, tables = source
    db = repository(factory)
    payload = deepcopy(BIOGRAPHIES[0])
    payload['name'] = 'A very long name ' * 40
    payload['category'] = 'A very long category ' * 40
    payload['facts'] = [{'key': 'occupation_' + 'x' * 120, 'label': 'Long label ' * 40, 'values': ['Engineer <founder>', 'Author & editor']}]
    payload['sections'][0]['paragraphs'] = ['Literal <markup> & unnormalized  spacing.']
    payload = validated_document(payload)
    db.create_content(payload)
    assert db.get_by_slug(payload['slug']) == payload
    with engine.connect() as connection:
        native = connection.execute(select(tables['content']).where(tables['content'].c.seoUrl == payload['slug'])).mappings().one()
        assert len(native['title']) <= 255
        category = connection.execute(select(tables['content']).where(tables['content'].c.id == native['content_category_id'])).mappings().one()
        assert len(category['title']) <= 255
        public_key = connection.execute(select(tables['attributekey']).where(tables['attributekey'].c.public == 1)).mappings().one()
        assert len(public_key['uniqueKey']) <= 100 and len(public_key['displayText']) <= 255


def test_native_product_specifications_update_after_api_write(source):
    engine, factory, tables = source
    db = repository(factory)
    payload = next(deepcopy(doc) for doc in sample_type_documents().values() if doc['kind'] == 'product')
    db.create_content(payload)
    with engine.begin() as connection:
        native = connection.execute(select(tables['content']).where(tables['content'].c.seoUrl == payload['slug'])).mappings().one()
        public_key = connection.execute(select(tables['attributekey'].c.id).where(tables['attributekey'].c.public == 1)).scalars().first()
        connection.execute(update(tables['attribute']).where(tables['attribute'].c.content_id == native['id'], tables['attribute'].c.attributekey_id == public_key).values(value='Edited product specification'))
    assert 'Edited product specification' in str(db.get_content('product', payload['slug'])['specifications'])


def test_request_views_share_lazy_reflection_without_reusing_content(source):
    engine, factory, tables = source
    db = repository(factory)
    inspections = []
    def observe(connection, cursor, statement, parameters, context, executemany):
        if statement.lower().startswith('pragma'):
            inspections.append(statement)
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        db.for_request().get_by_slug('old-person')
        assert inspections
        inspections.clear()
        db.for_request().get_by_slug('old-person')
        assert inspections == []
    finally:
        event.remove(engine, 'before_cursor_execute', observe)


def test_replace_preserves_original_legacy_paths_and_static_type(source):
    engine, factory, tables = source
    with engine.begin() as connection:
        connection.execute(update(tables['content']).where(tables['content'].c.id == 1).values(seoUrl='Old Person', type='static'))
    db = repository(factory)
    payload = db.get_content('article', 'old-person')
    replacement = dict(payload, summary='Edited policy')
    db.replace_content('article', 'old-person', replacement, document_etag(payload))
    assert db.get_alias('/static/Old Person') == {'kind': 'article', 'slug': 'old-person'}
    assert db.get_content('article', 'old-person') == replacement
    with engine.connect() as connection:
        row = connection.execute(select(tables['content']).where(tables['content'].c.id == 1)).mappings().one()
        assert row['type'] == 'static' and row['seoUrl'] == 'Old Person'


def test_original_product_facts_are_specifications_without_presentation_metadata(source):
    engine, factory, tables = source
    with engine.begin() as connection:
        connection.execute(update(tables['content']).where(tables['content'].c.id == 1).values(type='product'))
        connection.execute(insert(tables['attributekey']), dict(id=1, uniqueKey='capacity', displayText='Capacity', public=1))
        connection.execute(insert(tables['attribute']), dict(id=1, content_id=1, attributekey_id=1, value='128 GB', published=1))
    db = repository(factory)
    assert db.get_content('product', 'old-person')['specifications'] == [{'key': 'capacity', 'label': 'Capacity', 'value': '128 GB'}]


@pytest.mark.parametrize('encoded', ['[]', 'null', '"scalar"', '123', '{"present":true,"value":123}'])
def test_malformed_optional_presentation_attributes_do_not_hide_native_pages(source, encoded):
    engine, factory, tables = source
    with engine.begin() as connection:
        connection.execute(insert(tables['attributekey']), dict(id=1, uniqueKey='__pythoncontent_v1__name', displayText='name', public=0))
        connection.execute(insert(tables['attribute']), dict(id=1, content_id=1, attributekey_id=1, value=encoded, published=1))
    assert repository(factory).get_by_slug('old-person')['name'] == 'Old Person'


def test_wrong_type_presentation_override_with_matching_signature_is_ignored(source):
    import json
    engine, factory, tables = source
    db = repository(factory)
    payload = deepcopy(BIOGRAPHIES[0])
    db.create_content(payload)
    with engine.begin() as connection:
        key = connection.execute(select(tables['attributekey'].c.id).where(tables['attributekey'].c.uniqueKey == '__pythoncontent_v1__name')).scalar_one()
        attribute = connection.execute(select(tables['attribute']).where(tables['attribute'].c.attributekey_id == key)).mappings().one()
        encoded = json.loads(attribute['value'])
        encoded['value'] = 123
        connection.execute(update(tables['attribute']).where(tables['attribute'].c.id == attribute['id']).values(value=json.dumps(encoded)))
    current = db.get_by_slug(payload['slug'])
    assert current['name'] == payload['name']
    assert current['summary'] == payload['summary']
    assert len(db.list_documents()) == 2


@pytest.mark.parametrize('cover', [
    {'kind': 'image', 'src': '/static/example.jpg', 'alt': 'Static portrait'},
    {'kind': 'image', 'src': 'https://cdn.example.org/photo.jpg', 'alt': 'Remote portrait'},
    {'kind': 's3', 'key': 'originals/portrait.jpg', 'alt': 'S3 portrait', 'variants': {'card': 'cards/portrait.jpg', 'detail': 'details/portrait.jpg'}},
])
def test_cover_types_and_optional_product_fields_remain_exact(source, cover):
    _, factory, _ = source
    payload = next(deepcopy(doc) for doc in sample_type_documents().values() if doc['kind'] == 'product')
    payload.update(cover=cover, purchase_url='https://example.org/buy', updated={'date': '2026-01-01', 'label': 'Edited New Year'}, sources=[{'name': 'Product source', 'url': 'https://example.org/reference'}])
    payload = validated_document(payload)
    db = repository(factory)
    db.create_content(payload)
    assert repository(factory).get_content('product', payload['slug']) == payload


def test_prefixed_schema_reflection_never_loads_private_user_table():
    from pythoncontent.legacy_schema import legacy_metadata
    engine = create_engine('sqlite://')
    metadata = legacy_metadata('site_')
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(insert(metadata.tables['site_content']), dict(id=1, seoUrl='prefixed-person', type='biography', title='Prefixed Person', published=1))
        connection.execute(insert(metadata.tables['site_version']), dict(id=1, content_id=1, status=1, summary='Prefix summary', detail='<p>Prefix body.</p>'))
    db = repository(sessionmaker(engine), table_prefix='site_')
    assert db.get_by_slug('prefixed-person')['name'] == 'Prefixed Person'
    assert set(db._tables) == {'content', 'version', 'attribute', 'attributekey', 'image', 'tag', 'content_tag'}
    assert 'site_user' not in db._tables['content'].metadata.tables


def test_native_s3_image_caption_and_title_edits_keep_the_asset_visible(source):
    engine, factory, tables = source
    payload = deepcopy(BIOGRAPHIES[0])
    asset = {'kind': 's3', 'key': 'tenants/default/images/portrait.jpg', 'alt': 'Original portrait'}
    payload['cover'] = asset
    payload['images'] = [{'id': 'portrait', 'image': asset, 'caption': 'Original caption'}]
    db = repository(factory)
    db.create_content(payload)
    with engine.begin() as connection:
        native = connection.execute(select(tables['content']).where(tables['content'].c.seoUrl == payload['slug'])).mappings().one()
        connection.execute(update(tables['image']).where(tables['image'].c.content_id == native['id']).values(caption='Laravel caption', title='Laravel alt'))
    current = db.get_by_slug(payload['slug'])
    assert current['cover'] == {'kind': 's3', 'key': asset['key'], 'alt': 'Laravel alt'}
    assert current['images'] and all(image['image']['kind'] == 's3' and image['caption'] == 'Laravel caption' for image in current['images'])


def test_native_keywords_invalidate_api_seo_override(source):
    engine, factory, tables = source
    db = repository(factory)
    payload = deepcopy(BIOGRAPHIES[0])
    payload['seo'] = {'title': 'API title', 'description': 'API description'}
    db.create_content(payload)
    assert db.get_by_slug(payload['slug'])['seo'] == payload['seo']
    with engine.begin() as connection:
        connection.execute(update(tables['content']).where(tables['content'].c.seoUrl == payload['slug']).values(keywords='Age and Career'))
    assert db.get_by_slug(payload['slug'])['seo'] == {
        'title': payload['name'] + ' Age and Career',
        'description': payload['name'] + ' Age and Career | ' + payload['summary'],
    }


@pytest.mark.parametrize('source_field', ['version', 'attribute', 'image', 'video', 'created'])
def test_native_activity_changes_invalidate_api_updated_override(source, source_field):
    engine, factory, tables = source
    db = repository(factory)
    payload = deepcopy(BIOGRAPHIES[0])
    payload['cover'] = {'kind': 'image', 'src': 'https://example.org/portrait.jpg', 'alt': 'Portrait'}
    payload['facts'] = [{'key': 'occupation', 'label': 'Occupation', 'value': 'Writer'}]
    payload['videos'] = [{'title': 'Interview', 'description': 'Public interview', 'youtube_id': 'sZkP9nTZ_cA'}]
    payload['updated'] = {'date': '2020-04-03', 'label': 'Editorial update label'}
    db.create_content(payload)
    assert db.get_by_slug(payload['slug'])['updated'] == payload['updated']
    with engine.begin() as connection:
        native = connection.execute(select(tables['content']).where(tables['content'].c.seoUrl == payload['slug'])).mappings().one()
        if source_field == 'version':
            statement = update(tables['version']).where(tables['version'].c.id == native['version_id'])
        elif source_field == 'attribute':
            public_keys = select(tables['attributekey'].c.id).where(tables['attributekey'].c.public == 1)
            statement = update(tables['attribute']).where(tables['attribute'].c.content_id == native['id'], tables['attribute'].c.attributekey_id.in_(public_keys))
        elif source_field == 'image':
            statement = update(tables['image']).where(tables['image'].c.id == native['image_id'])
        elif source_field == 'video':
            statement = update(tables['content']).where(tables['content'].c.content_parent_id == native['id'], tables['content'].c.type == 'video')
        else:
            statement = update(tables['content']).where(tables['content'].c.id == native['id'])
        connection.execute(statement.values(created=datetime(2030, 1, 2)))
    assert db.get_by_slug(payload['slug'])['updated'] == {'date': '2020-04-03', 'label': 'April 3, 2020'}


def test_recent_browse_returns_newest_native_biographies_before_alphabetical_names(source):
    engine, factory, tables = source
    with engine.begin() as connection:
        connection.execute(insert(tables['content']), [
            dict(id=index, seoUrl=f'person-{index}', type='biography', title=f'Person {index:02}', published=1)
            for index in range(2, 24)])
        connection.execute(insert(tables['content']), [
            dict(id=30, seoUrl='draft', type='biography', title='Draft', published=0, deleted_at=None),
            dict(id=31, seoUrl='article', type='static', title='Article', published=1, deleted_at=None),
            dict(id=32, seoUrl='deleted', type='biography', title='Deleted', published=1, deleted_at=datetime(2020, 1, 1))])
    page = repository(factory).browse_recent()
    assert [item['slug'] for item in page.items] == [f'person-{index}' for index in range(23, 3, -1)]
    assert page.total == 23 and page.page == 1 and page.page_size == 20
    assert 'sections' not in page.items[0]
    assert [item['slug'] for item in repository(factory).browse_recent(page_size=2).items] == ['person-23', 'person-22']
