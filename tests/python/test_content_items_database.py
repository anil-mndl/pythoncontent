"""The existing Biog content_items rows are the only content store."""
from copy import deepcopy
from datetime import datetime, timezone
import importlib

import pytest
from sqlalchemy import Boolean, Column, DateTime, Integer, JSON, MetaData, String, Table, create_engine, insert, select, update
from sqlalchemy.orm import sessionmaker

from pythoncontent.content_schema import validated_document
from pythoncontent.content_versions import ContentAlreadyExists, ContentNotFound, ContentPreconditionFailed, document_etag
from pythoncontent.mock_data import BIOGRAPHIES, sample_type_documents


def repository(factory, **options):
    try:
        cls = importlib.import_module('pythoncontent.content_items_database').ContentItemsDatabase
    except ModuleNotFoundError as exc:
        if exc.name != 'pythoncontent.content_items_database':
            raise
        raise AssertionError('The existing content_items repository must exist') from None
    return cls(factory, **options)


@pytest.fixture
def source():
    engine = create_engine('sqlite://')
    metadata = MetaData()
    table = Table('content_items', metadata,
        Column('id', Integer, primary_key=True), Column('kind', String(9), nullable=False),
        Column('slug', String(255), nullable=False, unique=True), Column('document', JSON, nullable=False),
        Column('is_published', Boolean, nullable=False), Column('published_at', DateTime(timezone=True), nullable=False),
        Column('created_at', DateTime(timezone=True), nullable=False), Column('updated_at', DateTime(timezone=True), nullable=False))
    metadata.create_all(engine)
    now = datetime(2020, 1, 1, tzinfo=timezone.utc)
    payload = deepcopy(BIOGRAPHIES[0])
    from pythoncontent.content_item_codec import encode_content_item
    native_document = encode_content_item(payload)
    with engine.begin() as connection:
        connection.execute(insert(table), dict(id=11, kind='BIOGRAPHY', slug=payload['slug'], document=native_document,
            is_published=True, published_at=now, created_at=now, updated_at=now))
    return engine, sessionmaker(engine), table, payload


def test_reads_existing_rows_without_copying_or_rewriting_and_hides_unpublished(source):
    engine, factory, table, payload = source
    db = repository(factory)
    with engine.connect() as connection:
        before = dict(connection.execute(select(table)).mappings().one())
    assert db.backend == 'postgres' and db.session_factory is factory
    assert db.get_by_slug(payload['slug']) == payload
    assert db.list_documents() == [payload]
    assert db.for_tenant('people').get_by_slug(payload['slug']) == payload
    assert db.get_alias('/biography/' + payload['slug']) == {'kind': 'biography', 'slug': payload['slug']}
    assert db.get_alias('/' + payload['slug']) == {'kind': 'biography', 'slug': payload['slug']}
    assert db.ping()
    with engine.connect() as connection:
        assert dict(connection.execute(select(table)).mappings().one()) == before
    with engine.begin() as connection:
        connection.execute(update(table).values(is_published=False))
    assert db.get_by_slug(payload['slug']) is None
    assert db.get_alias('/' + payload['slug']) is None


@pytest.mark.parametrize(('body', 'second_page'), [('', ''), ('<iframe>Hidden only</iframe>', ''),
    ('<svg>Hidden only</svg>', ''), ('<form>Hidden only</form>', ''), ('<script>', 'Hidden script continuation')])
def test_link_discovery_excludes_synthesized_body_fallback(source, body, second_page):
    engine, factory, table, payload = source
    db = repository(factory)
    assert db.link_discovery().candidates([payload['name']])['count'] == 1
    with engine.begin() as connection:
        row = dict(connection.execute(select(table)).mappings().one())
        native = dict(row['document'], body_html=body, body_html_page_1=second_page, summary='Only a fallback summary')
        connection.execute(update(table).values(document=native))
    assert db.link_discovery().candidates([payload['name']])['count'] == 0
    assert db.link_discovery().validate([{'kind': payload['kind'], 'slug': payload['slug']}])['results'][0]['reason'] == 'not_linkable'


@pytest.mark.parametrize('payload', [deepcopy(BIOGRAPHIES[1]), *sample_type_documents().values()])
def test_typed_roundtrip_original_table_identity_and_soft_delete(source, payload):
    engine, factory, table, _ = source
    db = repository(factory)
    payload = validated_document(deepcopy(payload))
    assert db.create_content(payload) == payload
    assert repository(factory).get_content(payload['kind'], payload['slug']) == payload
    with engine.connect() as connection:
        native = dict(connection.execute(select(table).where(table.c.slug == payload['slug'])).mappings().one())
        assert native['kind'] == ('BIOGRAPHY' if payload['kind'] == 'biography' else 'ARTICLE')
        assert native['id'] > 11 and native['is_published']
        assert native['published_at'] and native['created_at'] and native['updated_at']
        if payload['kind'] == 'product':
            assert native['document']['_pythoncontent_kind'] == 'product'
            assert db.get_alias('/article/' + payload['slug']) == {'kind': 'product', 'slug': payload['slug']}
    replacement = dict(payload, summary='Updated summary')
    assert db.replace_content(payload['kind'], payload['slug'], replacement, document_etag(payload)) == replacement
    with pytest.raises(ContentPreconditionFailed):
        db.delete_content(payload['kind'], payload['slug'], document_etag(payload))
    db.delete_content(payload['kind'], payload['slug'], document_etag(replacement))
    assert db.get_content(payload['kind'], payload['slug']) is None
    with engine.connect() as connection:
        retained = connection.execute(select(table).where(table.c.id == native['id'])).mappings().one()
        assert retained['is_published'] is False
        assert retained['created_at'] == native['created_at']
    with pytest.raises(ContentAlreadyExists):
        db.create_content(payload)


def test_native_edit_preserves_unknown_fields_and_invalidates_version(source):
    engine, factory, table, payload = source
    db = repository(factory)
    from pythoncontent.content_item_codec import encode_content_item
    native_document = dict(encode_content_item(payload), summary='Native edit', future_editor_field={'keep': True})
    with engine.begin() as connection:
        connection.execute(update(table).values(document=native_document))
    current = db.get_by_slug(payload['slug'])
    assert current['summary'] == 'Native edit'
    with pytest.raises(ContentPreconditionFailed):
        db.replace(payload['slug'], payload, document_etag(payload))
    replacement = dict(current, summary='API edit')
    db.replace(payload['slug'], replacement, document_etag(current))
    with engine.connect() as connection:
        native = connection.execute(select(table)).mappings().one()
        assert native['id'] == 11
        assert native['document']['future_editor_field'] == {'keep': True}


def test_global_slug_uniqueness_atomic_import_and_catalog(source):
    engine, factory, table, existing = source
    db = repository(factory)
    payload = deepcopy(BIOGRAPHIES[1])
    with pytest.raises(ContentAlreadyExists):
        db.import_contents([payload, payload])
    assert db.get_by_slug(payload['slug']) is None
    article = next(item for item in sample_type_documents().values() if item['kind'] == 'article')
    with pytest.raises(ContentAlreadyExists):
        db.create_content(dict(article, slug=existing['slug']))
    assert db.import_contents([payload]) == 1
    assert db.import_contents([dict(payload, summary='Do not overwrite')], skip_existing=True) == 0
    assert db.get_by_slug(payload['slug']) == payload
    assert len(db.list_documents()) == 2
    assert db.browse(query=payload['name']).total == 1
    assert sum(item.count for item in db.category_counts()) == 2
    assert db.list_content_summaries(query=payload['name'])['total'] == 1
    db.save(dict(payload, summary='Saved edit'))
    assert db.get_by_slug(payload['slug'])['summary'] == 'Saved edit'
    with pytest.raises(ContentNotFound):
        db.delete_content('biography', 'missing', 'missing')


def test_external_transaction_rollback_and_request_scoped_reads(source):
    engine, factory, table, payload = source
    db = repository(factory)
    with pytest.raises(RuntimeError):
        with engine.begin() as connection:
            assert db.import_contents([BIOGRAPHIES[1]], connection=connection) == 1
            raise RuntimeError('cancel import')
    assert db.get_by_slug(BIOGRAPHIES[1]['slug']) is None
    request = db.for_request()
    assert request.get_by_slug(payload['slug']) == payload
    with engine.begin() as connection:
        from pythoncontent.content_item_codec import encode_content_item
        connection.execute(update(table).values(document=encode_content_item(dict(payload, summary='External change'))))
    assert request.get_by_slug(payload['slug']) == payload
    assert db.for_request().get_by_slug(payload['slug'])['summary'] == 'External change'
    request.create_content(BIOGRAPHIES[1])
    returned = request.get_by_slug(BIOGRAPHIES[1]['slug'])
    returned['summary'] = 'Caller mutation'
    assert request.get_by_slug(BIOGRAPHIES[1]['slug']) == BIOGRAPHIES[1]


def test_only_content_items_reflected_once_across_request_clones(source, monkeypatch):
    _, factory, _, payload = source
    module = importlib.import_module('pythoncontent.content_items_database')
    original = module.Table
    calls = []
    def reflect(name, *args, **options):
        calls.append((name, options.get('resolve_fks')))
        return original(name, *args, **options)
    monkeypatch.setattr(module, 'Table', reflect)
    db = repository(factory)
    assert calls == []
    assert db.for_request().get_by_slug(payload['slug'])
    assert db.for_request().get_by_slug(payload['slug'])
    assert calls == [('content_items', False)]
    with pytest.raises(ValueError):
        repository(factory, table_prefix='unsafe; ')


def test_native_partial_document_reads_without_rewriting_and_boolean_controls_publication(source):
    engine, factory, table, _ = source
    native = {'full_name': 'John Walsh', 'summary': 'An advocate.',
              'body_html': '<p>First page.</p>',
              'body_html_page_1': '<h2>Career</h2><p>Second page.</p>',
              'quick_facts': [{'label': 'Profession', 'value': 'Television personality'}],
              'locked': False, 'youtube_embed_url': 'https://www.youtube.com/embed/X-C7zs2Gsm4',
              'seo_title': 'John Walsh', 'seo_description': 'An advocate.',
              'hero_image_url': 'https://example.com/walsh.jpg'}
    with engine.begin() as connection:
        connection.execute(update(table).values(slug='john-walsh', document=native,
                           published_at=datetime(2100, 1, 1, tzinfo=timezone.utc)))
    db = repository(factory)
    document = db.get_by_slug('john-walsh')
    assert document['name'] == 'John Walsh'
    assert document['summary'] == 'An advocate.'
    assert 'First page.' in str(document['sections'])
    assert 'Second page.' in str(document['sections'])
    with engine.connect() as connection:
        assert connection.execute(select(table.c.document)).scalar_one() == native


def test_etag_replacement_and_delete_lock_the_native_row(source):
    engine, factory, _, payload = source
    from sqlalchemy.dialects import postgresql
    from sqlalchemy import event
    statements = []
    def record(orm_execute_state):
        statement = orm_execute_state.statement
        if getattr(statement, 'is_select', False):
            statements.append(str(statement.compile(dialect=postgresql.dialect())))
    event.listen(SessionForLockTest := factory.class_, 'do_orm_execute', record)
    try:
        db = repository(factory)
        db.replace(payload['slug'], payload, document_etag(payload))
        db.delete_content('biography', payload['slug'], document_etag(payload))
    finally:
        event.remove(SessionForLockTest, 'do_orm_execute', record)
    locked = [statement for statement in statements if 'FOR UPDATE' in statement]
    assert len(locked) == 2
    assert all('content_items.slug =' in statement for statement in locked)


def test_article_without_editorial_publication_date_roundtrips(source):
    _, factory, _, _ = source
    article = deepcopy(next(item for item in sample_type_documents().values() if item['kind'] == 'article'))
    article.pop('published', None)
    article = validated_document(article)
    db = repository(factory)
    assert db.create_content(article) == article
    assert db.get_content('article', article['slug']) == article


def test_article_publication_date_uses_native_column_and_native_edits_invalidate_etag(source):
    engine, factory, table, _ = source
    article = deepcopy(next(item for item in sample_type_documents().values() if item['kind'] == 'article'))
    article['published'] = '2021-04-15'
    db = repository(factory)
    db.create_content(article)
    with engine.connect() as connection:
        timestamp = connection.execute(select(table.c.published_at).where(table.c.slug == article['slug'])).scalar_one()
        assert timestamp.date().isoformat() == '2021-04-15'
    replacement = dict(article, published='2022-05-16')
    db.replace_content('article', article['slug'], replacement, document_etag(article))
    with engine.connect() as connection:
        timestamp = connection.execute(select(table.c.published_at).where(table.c.slug == article['slug'])).scalar_one()
        assert timestamp.date().isoformat() == '2022-05-16'
    assert db.get_content('article', article['slug']) == replacement
    with engine.begin() as connection:
        connection.execute(update(table).where(table.c.slug == article['slug']).values(published_at=datetime(2023, 6, 17, tzinfo=timezone.utc)))
    assert db.get_content('article', article['slug'])['published'] == '2023-06-17'
    with pytest.raises(ContentPreconditionFailed):
        db.replace_content('article', article['slug'], replacement, document_etag(replacement))


def test_same_publication_date_edits_and_omission_preserve_native_timestamp(source):
    engine, factory, table, _ = source
    article = deepcopy(next(item for item in sample_type_documents().values() if item['kind'] == 'article'))
    article['published'] = '2021-04-15'
    db = repository(factory)
    db.create_content(article)
    timestamp = datetime(2021, 4, 15, 14, 23, 45, 123456, tzinfo=timezone.utc)
    with engine.begin() as connection:
        connection.execute(update(table).where(table.c.slug == article['slug']).values(published_at=timestamp))
    changed = dict(article, summary='Same date edit')
    db.replace_content('article', article['slug'], changed, document_etag(article))
    with engine.connect() as connection:
        stored = connection.execute(select(table.c.published_at).where(table.c.slug == article['slug'])).scalar_one()
        assert stored.replace(tzinfo=timezone.utc) == timestamp
    omitted = dict(changed)
    omitted.pop('published')
    db.save(omitted)
    assert db.get_content('article', article['slug']) == omitted
    with engine.connect() as connection:
        stored = connection.execute(select(table.c.published_at).where(table.c.slug == article['slug'])).scalar_one()
        assert stored.replace(tzinfo=timezone.utc) == timestamp
    with engine.begin() as connection:
        connection.execute(update(table).where(table.c.slug == article['slug']).values(published_at=datetime(2024, 7, 18, tzinfo=timezone.utc)))
    assert db.get_content('article', article['slug'])['published'] == '2024-07-18'


def test_publication_date_compares_utc_day_and_preserves_non_utc_native_instant(source):
    from datetime import timedelta
    _, factory, _, _ = source
    db = repository(factory)
    article = deepcopy(next(item for item in sample_type_documents().values() if item['kind'] == 'article'))
    article['published'] = '2021-04-15'
    stored = datetime(2021, 4, 14, 20, 23, 45, 123456, tzinfo=timezone(timedelta(hours=-4)))
    assert db._publication_timestamp(article, stored) is stored
    article['published'] = '2021-04-16'
    assert db._publication_timestamp(article, stored) == datetime(2021, 4, 16, tzinfo=timezone.utc)
