"""Schema isolation and non-destructive cloud import contracts."""

from importlib import import_module

import pytest

from pythoncontent.legacy_copy import Column, ForeignKey, Index, Table, prepare_table


@pytest.mark.parametrize('builder', ['create_table_statement', 'constraint_statements', 'foreign_key_statements'])
def test_legacy_ddl_can_target_an_isolated_schema(builder):
    from pythoncontent import legacy_copy
    table = prepare_table(Table('child', (Column('id', 'int', 'int(11)'),), (),
        indexes=(Index('PRIMARY', ('id',), unique=True, primary=True),),
        foreign_keys=(ForeignKey('fk', ('id',), 'parent', ('id',)),)))
    result = getattr(legacy_copy, builder)(table, schema='biog_legacy')
    statements = result if isinstance(result, list) else [result]
    for statement in statements:
        text = statement.as_string()
        assert '"biog_legacy"."child"' in text
        assert '"public"' not in text
        if builder == 'foreign_key_statements':
            assert '"biog_legacy"."parent"' in text


def test_cloud_module_does_not_connect_on_import():
    try:
        module = import_module('pythoncontent.cloud_migration')
    except ModuleNotFoundError:
        pytest.fail('Cloud migration utility is not implemented')
    assert callable(module.migrate_to_cloud)



def test_archive_prefix_applies_to_tables_indexes_and_referenced_tables():
    from pythoncontent import legacy_copy
    table = prepare_table(Table('child', (Column('id', 'int', 'int(11)'),), (),
        indexes=(Index('PRIMARY', ('id',), unique=True, primary=True),),
        foreign_keys=(ForeignKey('fk', ('id',), 'parent', ('id',)),)))
    for builder in (legacy_copy.create_table_statement, legacy_copy.constraint_statements,
                    legacy_copy.foreign_key_statements):
        result = builder(table, table_prefix='biog_legacy__')
        for statement in result if isinstance(result, list) else [result]:
            assert '"public"."biog_legacy__child"' in statement.as_string()
    assert '"public"."biog_legacy__parent"' in legacy_copy.foreign_key_statements(
        table, table_prefix='biog_legacy__')[0].as_string()


@pytest.mark.parametrize('arguments', [[], ['--apply']])
def test_cloud_cli_requires_explicit_site(arguments):
    from pythoncontent import cloud_migration
    with pytest.raises(SystemExit) as error:
        cloud_migration.main(arguments)
    assert error.value.code == 2


def test_cloud_cli_passes_selected_site_for_dry_run(monkeypatch, capsys):
    from pythoncontent import cloud_migration
    calls = []
    monkeypatch.setattr(cloud_migration, 'load_environment', lambda: None)
    monkeypatch.setattr(cloud_migration, 'migrate_to_cloud', lambda **kwargs:
                        calls.append(kwargs) or {'conversion': {}, 'site': 'people', 'applied': False})
    assert cloud_migration.main(['--site', 'people']) == 0
    assert calls == [{'apply': False, 'site_id': 'people', 'include_archive': None}]
    assert 'people' in capsys.readouterr().out


@pytest.mark.parametrize('include_archive', [None, True, False])
def test_cloud_migration_resolves_one_site_and_closes_registry(monkeypatch, include_archive):
    from types import SimpleNamespace
    from pythoncontent import cloud_migration
    selected = SimpleNamespace(tenant=SimpleNamespace(id='people'), engine=object())
    calls = []
    registry = SimpleNamespace(get=lambda id: calls.append(id) or selected,
                               close=lambda: calls.append('closed'))
    monkeypatch.setattr(cloud_migration, 'create_site_registry', lambda: registry)
    monkeypatch.setattr(cloud_migration, '_migrate_to_selected_site',
                        lambda site, **kwargs: calls.append((site, kwargs)) or {'site': site.tenant.id})
    assert cloud_migration.migrate_to_cloud(
        site_id='people', tenant_id='default', include_archive=include_archive) == {'site': 'people'}
    assert calls == ['people', (selected, {'apply': False, 'include_archive': include_archive}), 'closed']


def test_cloud_unknown_site_fails_before_source_reads_and_closes(monkeypatch):
    from types import SimpleNamespace
    from pythoncontent import cloud_migration
    calls = []
    def unknown(id):
        calls.append(id)
        raise ValueError('Unknown site')
    registry = SimpleNamespace(get=unknown, close=lambda: calls.append('closed'))
    monkeypatch.setattr(cloud_migration, 'create_site_registry', lambda: registry)
    monkeypatch.setattr(cloud_migration, 'read_snapshot', lambda: pytest.fail('must not read source'))
    with pytest.raises(ValueError, match='Unknown'):
        cloud_migration.migrate_to_cloud(site_id='unknown')
    assert calls == ['unknown', 'closed']


def test_cloud_default_python_entrypoint_selects_configured_default(monkeypatch):
    from types import SimpleNamespace
    from pythoncontent import cloud_migration
    calls = []
    registry = SimpleNamespace(get=lambda id: calls.append(id) or object(), close=lambda: None)
    monkeypatch.setattr(cloud_migration, 'create_site_registry', lambda: registry)
    monkeypatch.setattr(cloud_migration, '_migrate_to_selected_site', lambda *args, **kwargs: {})
    assert cloud_migration.migrate_to_cloud() == {}
    assert calls == ['default']


def test_selected_cloud_dry_run_reports_selected_tenant_without_connecting(monkeypatch):
    from types import SimpleNamespace
    from pythoncontent import cloud_migration, legacy_documents
    from test_content_type_schema import typed_document
    selected = SimpleNamespace(tenant=SimpleNamespace(id='people'), engine=None)
    monkeypatch.setattr(cloud_migration, 'read_snapshot', lambda: SimpleNamespace(captured_at='now'))
    monkeypatch.setattr(cloud_migration, 'prepare_snapshot', lambda snapshot: [])
    monkeypatch.setattr(legacy_documents, 'convert_legacy', lambda source:
                        SimpleNamespace(documents=[typed_document()], aliases=[], report={}))
    report = cloud_migration._migrate_to_selected_site(selected)
    assert report['site'] == report['tenant_id'] == 'people'
    assert report['public_documents'] == 1
    assert report['applied'] is False


def test_selected_cloud_migration_rejects_foreign_managed_images_before_writes(monkeypatch):
    from types import SimpleNamespace
    from pythoncontent import cloud_migration, legacy_documents
    from test_content_type_schema import typed_document
    foreign = typed_document()
    foreign['cover'] = {'kind': 's3', 'key': 'tenants/other/images/photo.jpg', 'alt': 'Photo'}
    engine = SimpleNamespace(begin=lambda: pytest.fail('must not open write transaction'))
    selected = SimpleNamespace(tenant=SimpleNamespace(id='people'), engine=engine)
    monkeypatch.setattr(cloud_migration, 'read_snapshot', lambda: SimpleNamespace(captured_at='now'))
    monkeypatch.setattr(cloud_migration, 'prepare_snapshot', lambda snapshot: [])
    monkeypatch.setattr(legacy_documents, 'convert_legacy', lambda source:
                        SimpleNamespace(documents=[foreign], aliases=[], report={}))
    with pytest.raises(ValueError, match='belong'):
        cloud_migration._migrate_to_selected_site(selected, apply=True)


def test_cloud_migration_real_registry_helper_uses_site_runtime_module(monkeypatch):
    from types import SimpleNamespace
    from pythoncontent import cloud_migration, site_runtime, tenancy
    tenants = object()
    selected = object()
    calls = []
    registry = SimpleNamespace(get=lambda id: calls.append(id) or selected,
                               close=lambda: calls.append('closed'))
    monkeypatch.setattr(tenancy.TenantRegistry, 'from_environment', classmethod(lambda cls: tenants))
    monkeypatch.setattr(site_runtime.SiteRuntimeRegistry, 'from_environment',
                        classmethod(lambda cls, configured: calls.append(configured) or registry))
    monkeypatch.setattr(cloud_migration, '_migrate_to_selected_site',
                        lambda site, **kwargs: {'selected': site is selected})
    assert cloud_migration.migrate_to_cloud(site_id='people') == {'selected': True}
    assert calls == [tenants, 'people', 'closed']


@pytest.mark.parametrize(('site_id', 'include_archive', 'expected'), [
    ('people', None, False), ('default', None, False),
    ('people', True, True), ('default', False, False),
])
@pytest.mark.parametrize('document_count', [0, 1])
def test_applied_migration_uses_original_tables_and_limits_private_copy(
        monkeypatch, site_id, include_archive, expected, document_count):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from pythoncontent import cloud_migration, legacy_documents, runtime
    from pythoncontent.models import Base
    from test_content_type_schema import typed_document

    calls = []
    raw = object()
    class Connection:
        connection = SimpleNamespace(driver_connection=raw)
        def exec_driver_sql(self, statement):
            pass
        def execute(self, *args):
            pytest.fail('migration must not insert documents or content_aliases')
    connection = Connection()
    class Engine:
        @contextmanager
        def begin(self):
            yield connection
        @contextmanager
        def connect(self):
            yield connection
    document = typed_document()
    def import_contents(documents, **kwargs):
        assert documents == [cloud_migration.validated_document(document)]
        assert kwargs == {'connection': connection, 'skip_existing': True}
        calls.append('import_relational')
        return 1
    selected = SimpleNamespace(tenant=SimpleNamespace(id=site_id), engine=Engine(),
        database=SimpleNamespace(table_prefix='selected__', import_contents=import_contents))
    table = prepare_table(Table('private_users', (Column('id', 'int', 'int(11)'),), ((1,),)))
    monkeypatch.setattr(cloud_migration, 'read_snapshot', lambda: SimpleNamespace(captured_at='now'))
    monkeypatch.setattr(cloud_migration, 'prepare_snapshot', lambda snapshot: [table])
    monkeypatch.setattr(legacy_documents, 'convert_legacy', lambda source: SimpleNamespace(
        documents=[document] if document_count else [], aliases=[{'path': '/old', 'kind': 'article', 'slug': 'example'}], report={}))
    def copy_archive(*args, **kwargs):
        assert kwargs == {'table_prefix': 'selected__'}
        calls.append('copy_archive')
        return {'tables': 1}, False
    monkeypatch.setattr(cloud_migration, 'copy_archive', copy_archive)
    monkeypatch.setattr(cloud_migration, 'verify_tables', lambda *args, **kwargs:
                        calls.append(('verify_archive', kwargs['table_prefix'])))
    monkeypatch.setattr(cloud_migration, 'existing_fingerprints', lambda connection, **kwargs: {})
    monkeypatch.setattr(runtime, 'initialize_schema', lambda bind, **kwargs:
                        calls.append(('initialize_relational', kwargs['table_prefix'])))
    monkeypatch.setattr(Base.metadata, 'create_all', lambda connection:
                        pytest.fail('JSONB metadata must not be initialized'))
    report = cloud_migration._migrate_to_selected_site(
        selected, apply=True, include_archive=include_archive)
    assert calls == (['copy_archive', ('initialize_relational', 'selected__'),
                      ('verify_archive', 'selected__')] if expected else
                     [('initialize_relational', 'selected__')] + (['import_relational'] if document_count else []))
    assert report['applied'] is True
    assert report['archive_included'] is expected
    assert report['archive_copied'] is expected
    assert report['archive_prefix'] == 'selected__'
    assert report['archive_tables'] == (1 if expected else 0)
    assert report['archive_rows'] == (1 if expected else 0)
    assert report['inserted_contents'] == (0 if expected else document_count)


def test_fingerprints_preserve_old_documents_and_only_exclude_selected_tables():
    from pythoncontent import cloud_migration
    rows = {'documents': [{'old': True}], 'content_aliases': [],
            'content': [{'untouched': True}], 'selected__content': [],
            'agent_api_keys': [], 'biog_legacy__extra': []}
    class Connection:
        def execute(self, statement):
            if isinstance(statement, str):
                return [(name,) for name in rows]
            name = statement.as_string().split('"')[3]
            return SimpleRows([(row,) for row in rows[name]])
    class SimpleRows(list):
        def fetchall(self):
            return self
    result = cloud_migration.existing_fingerprints(Connection(), owned_tables={'selected__content'})
    assert set(result) == {'documents', 'content_aliases', 'content', 'biog_legacy__extra'}


def test_copy_archive_can_target_unprefixed_tables_beside_unrelated_tables(monkeypatch):
    from pythoncontent import cloud_migration
    table = prepare_table(Table('content', (Column('id', 'int', 'int(11)'),), ()))
    calls = []
    class Connection:
        def execute(self, statement, parameters=None):
            if isinstance(statement, str):
                return [('unrelated',)]
            calls.append(statement.as_string())
    monkeypatch.setattr(cloud_migration, 'verify_tables', lambda *args, **kwargs: kwargs)
    result, reused = cloud_migration.copy_archive(Connection(), [table], table_prefix='')
    assert reused is False
    assert result['table_prefix'] == ''
    assert any('"public"."content"' in statement for statement in calls)
    assert all('biog_legacy__' not in statement for statement in calls)


def test_cloud_cli_requires_explicit_archive_opt_in_for_secondary_site(monkeypatch, capsys):
    from pythoncontent import cloud_migration
    calls = []
    monkeypatch.setattr(cloud_migration, 'load_environment', lambda: None)
    monkeypatch.setattr(cloud_migration, 'migrate_to_cloud', lambda **kwargs:
                        calls.append(kwargs) or {'conversion': {}, 'applied': False})
    assert cloud_migration.main(['--site', 'people', '--include-legacy-archive']) == 0
    assert calls == [{'apply': False, 'site_id': 'people', 'include_archive': True}]


@pytest.mark.parametrize('present', [
    ['selected__content'],
    ['selected__content', 'selected__version', 'selected__unexpected'],
])
def test_copy_archive_refuses_partial_or_extra_prefixed_tables(present):
    from pythoncontent import cloud_migration
    from pythoncontent.legacy_copy import CopyError
    tables = [prepare_table(Table(name, (Column('id', 'int', 'int(11)'),), ()))
              for name in ('content', 'version')]
    class Connection:
        def execute(self, statement, parameters=None):
            assert isinstance(statement, str), 'must not modify a mismatched target'
            return [(name,) for name in present]
    with pytest.raises(CopyError, match='does not match'):
        cloud_migration.copy_archive(Connection(), tables, table_prefix='selected__')
