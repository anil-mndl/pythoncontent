from sqlalchemy import insert, update

from pythoncontent.legacy_database import LegacyPostgresDatabase
from pythoncontent.public_catalog import PublicCatalog
from pythoncontent.content_versions import document_etag
from test_legacy_database import source
from test_link_discovery import document


def test_candidate_queries_share_native_snapshot_without_copying_corpus(source, monkeypatch):
    _, factory, _ = source
    calls = []
    read = LegacyPostgresDatabase._read
    def counted(self, session):
        calls.append(True)
        return read(self, session)
    monkeypatch.setattr(LegacyPostgresDatabase, '_read', counted)
    monkeypatch.setattr(PublicCatalog, 'list_content', lambda *_: (_ for _ in ()).throw(AssertionError('Do not copy the corpus')))
    repository = LegacyPostgresDatabase(factory)
    try:
        for query in ['Old', 'Person', 'Original body']:
            assert repository.for_public_request().link_discovery().candidates([query])['count'] == 1
        assert len(calls) == 1
        targets = [{'kind': 'biography', 'slug': 'old-person'}] * 100
        assert repository.for_request().link_discovery().validate(targets)['all_valid']
        assert len(calls) == 2
    finally:
        repository.close_public_cache()


def test_native_visibility_empty_bodies_and_keyword_metadata(source):
    engine, factory, tables = source
    with engine.begin() as connection:
        connection.execute(update(tables['content']).where(tables['content'].c.id == 1).values(keywords='semiconductor, processors'))
        empty_records = [(2, '', 1), (3, '<script>private needle</script>', 1), (4, '<p>Unapproved private body.</p>', 0),
                         (6, '<iframe>Hidden only</iframe>', 1), (7, '<svg>Hidden only</svg>', 1),
                         (8, '<form>Hidden only</form>', 1)]
        for identifier, body, status in empty_records:
            connection.execute(insert(tables['content']), dict(id=identifier, seoUrl=f'empty-{identifier}', type='biography', title='Empty biography', published=1, version_id=identifier))
            connection.execute(insert(tables['version']), dict(id=identifier, content_id=identifier, status=status, summary='Fallback summary', detail=body))
        connection.execute(insert(tables['content']), dict(id=5, seoUrl='hidden', type='biography', title='Hidden Person', published=0, version_id=5))
        connection.execute(insert(tables['version']), dict(id=5, content_id=5, status=1, summary='Private', detail='<p>Private body.</p>'))
    repository = LegacyPostgresDatabase(factory)
    try:
        service = repository.for_public_request().link_discovery()
        assert service.candidates(['Empty biography'])['count'] == 0
        assert service.candidates(['private'])['count'] == 0
        assert 'keywords' in service.candidates(['processors'])['results'][0]['matched_on']
        targets = [{'kind': 'biography', 'slug': f'empty-{i}'} for i, _, _ in empty_records] + [{'kind': 'biography', 'slug': 'hidden'}]
        assert [r['reason'] for r in repository.for_request().link_discovery().validate(targets)['results']] == ['not_linkable'] * len(empty_records) + ['not_found']
    finally:
        repository.close_public_cache()


def test_final_validation_reads_current_native_publication_even_with_warm_cache(source):
    engine, factory, tables = source
    repository = LegacyPostgresDatabase(factory)
    try:
        assert repository.for_public_request().link_discovery().candidates(['Old Person'])['count'] == 1
        with engine.begin() as connection:
            connection.execute(update(tables['content']).where(tables['content'].c.id == 1).values(published=0))
        # External changes can await the public snapshot's background refresh.
        assert repository.for_public_request().link_discovery().candidates(['Old Person'])['count'] == 1
        result = repository.for_request().link_discovery().validate([{'kind': 'biography', 'slug': 'old-person'}])
        assert result['results'][0]['reason'] == 'not_found'
    finally:
        repository.close_public_cache()


def test_api_writes_invalidate_candidate_snapshot(source):
    _, factory, _ = source
    repository = LegacyPostgresDatabase(factory)
    try:
        assert repository.for_public_request().link_discovery().candidates(['New target'])['count'] == 0
        data = document('article', 'new-target', 'New target')
        repository.for_request().create_content(data)
        assert repository.for_public_request().link_discovery().candidates(['New target'])['count'] == 1
        repository.for_request().delete_content('article', 'new-target', document_etag(data))
        assert repository.for_public_request().link_discovery().candidates(['New target'])['count'] == 0
    finally:
        repository.close_public_cache()
