"""Explicit site selection and atomic, ownership-checked JSON imports."""

from importlib import import_module
import json
from types import SimpleNamespace

import pytest

from pythoncontent.content_schema import validated_document
from test_content_type_schema import typed_document


def module():
    return import_module('pythoncontent.site_admin')


def site(engine=None, database=None):
    return SimpleNamespace(tenant=SimpleNamespace(id='people'), engine=engine,
                           database=database or Repository(), theme='editorial')


class Repository:
    table_prefix = ''

    def __init__(self, existing=False):
        self.existing = existing
        self.batches = []

    def import_contents(self, payloads):
        if self.existing:
            raise ValueError('Content already exists')
        self.batches.append(payloads)


class Engine:
    pass


def test_status_reads_only_selected_repository_summary():
    calls = []
    database = SimpleNamespace(backend='postgres', ping=lambda: True,
        list_content_summaries=lambda **kwargs: calls.append(kwargs) or {'total': 4})
    report = module().site_status(site(database=database))
    assert report == {'site': 'people', 'backend': 'postgres', 'theme': 'editorial',
                      'reachable': True, 'documents': 4}
    assert calls == [{'page_size': 1}]


def test_json_import_validates_foreign_media_before_opening_transaction():
    database = Repository()
    engine = Engine()
    foreign = typed_document(slug='foreign')
    foreign['cover'] = {'kind': 's3', 'key': 'tenants/other/images/picture.webp', 'alt': 'Photo'}
    with pytest.raises(ValueError, match='belong'):
        module().import_documents(site(engine, database), [typed_document(), foreign])
    assert database.batches == []


def test_json_import_refuses_duplicate_input_before_mutation():
    database = Repository()
    engine = Engine()
    with pytest.raises(ValueError, match='Duplicate'):
        module().import_documents(site(engine, database), [typed_document(), typed_document()])
    assert database.batches == []


def test_json_import_refuses_existing_identity_without_overwrite():
    database = Repository(existing=True)
    with pytest.raises(ValueError, match='already exists'):
        module().import_documents(site(Engine(), database), [typed_document()])
    assert database.batches == []


def test_json_import_delegates_one_complete_batch_to_selected_repository():
    database = Repository()
    engine = Engine()
    report = module().import_documents(site(engine, database), [typed_document(), typed_document('product')])
    assert database.batches == [[validated_document(typed_document()), validated_document(typed_document('product'))]]
    assert report == {'site': 'people', 'imported_documents': 2}


def test_json_import_rejects_ephemeral_mock_storage():
    with pytest.raises(ValueError, match='PostgreSQL'):
        module().import_documents(site(), [typed_document()])


@pytest.mark.parametrize('arguments', [['status'], ['init-schema'], ['import-json', 'content.json']])
def test_cli_requires_site(arguments):
    with pytest.raises(SystemExit) as error:
        module().main(arguments)
    assert error.value.code == 2


def test_cli_resolves_only_selected_site_and_closes_registry(monkeypatch, capsys):
    admin = module()
    calls = []
    database = SimpleNamespace(backend='mock', ping=lambda: True,
                              list_content_summaries=lambda **kwargs: {'total': 0})
    registry = SimpleNamespace(get=lambda id: calls.append(id) or site(database=database),
                               close=lambda: calls.append('closed'))
    monkeypatch.setattr(admin, 'load_environment', lambda: None)
    monkeypatch.setattr(admin, 'create_site_registry', lambda: registry)
    assert admin.main(['--site', 'people', 'status']) == 0
    assert calls == ['people', 'closed']
    assert json.loads(capsys.readouterr().out)['site'] == 'people'


def test_cli_initializes_only_selected_engine(monkeypatch, capsys):
    admin = module()
    selected = object()
    calls = []
    registry = SimpleNamespace(get=lambda id: site(selected), close=lambda: calls.append('closed'))
    monkeypatch.setattr(admin, 'load_environment', lambda: None)
    monkeypatch.setattr(admin, 'create_site_registry', lambda: registry)
    monkeypatch.setattr(admin, 'initialize_schema', lambda engine, **options: calls.append((engine, options)))
    assert admin.main(['--site', 'people', 'init-schema']) == 0
    assert calls == [(selected, {'table_prefix': ''}), 'closed']
    assert json.loads(capsys.readouterr().out) == {'site': 'people', 'schema_initialized': True}


def test_cli_errors_hide_exception_values(monkeypatch, capsys):
    admin = module()
    monkeypatch.setattr(admin, 'load_environment', lambda: None)
    def fail():
        raise ValueError('postgres://user:secret@private/database')
    monkeypatch.setattr(admin, 'create_site_registry', fail)
    assert admin.main(['--site', 'people', 'status']) == 1
    assert 'secret' not in capsys.readouterr().out


@pytest.mark.parametrize('as_array', [False, True])
def test_cli_imports_single_document_or_list_and_reports_only_counts(monkeypatch, tmp_path, capsys, as_array):
    admin = module()
    document = typed_document()
    document['title'] = 'Private imported title'
    path = tmp_path / 'documents.json'
    path.write_text(json.dumps([document] if as_array else document))
    database = Repository()
    selected = site(Engine(), database)
    calls = []
    registry = SimpleNamespace(get=lambda id: selected, close=lambda: calls.append('closed'))
    monkeypatch.setattr(admin, 'load_environment', lambda: None)
    monkeypatch.setattr(admin, 'create_site_registry', lambda: registry)
    assert admin.main(['--site', 'people', 'import-json', str(path)]) == 0
    output = capsys.readouterr().out
    assert json.loads(output) == {'site': 'people', 'imported_documents': 1}
    assert 'Private imported title' not in output
    assert calls == ['closed']
    assert database.batches == [[validated_document(document)]]


def test_cli_unknown_site_closes_registry_and_never_runs_command(monkeypatch, capsys):
    admin = module()
    calls = []
    def unknown(id):
        raise ValueError('private connection details')
    registry = SimpleNamespace(get=unknown, close=lambda: calls.append('closed'))
    monkeypatch.setattr(admin, 'load_environment', lambda: None)
    monkeypatch.setattr(admin, 'create_site_registry', lambda: registry)
    monkeypatch.setattr(admin, 'site_status', lambda selected: pytest.fail('must not execute command'))
    assert admin.main(['--site', 'unknown', 'status']) == 1
    assert calls == ['closed']
    assert 'private' not in capsys.readouterr().out


def test_json_import_rejects_invalid_later_document_before_any_write():
    database = Repository()
    engine = Engine()
    with pytest.raises(ValueError):
        module().import_documents(site(engine, database), [typed_document(), {'kind': 'article'}])
    assert database.batches == []


def test_real_registry_helper_imports_site_runtime_factory(monkeypatch):
    from pythoncontent import site_runtime, tenancy
    admin = module()
    tenants = object()
    expected = object()
    calls = []
    monkeypatch.setattr(tenancy.TenantRegistry, 'from_environment', classmethod(lambda cls: tenants))
    monkeypatch.setattr(site_runtime.SiteRuntimeRegistry, 'from_environment',
                        classmethod(lambda cls, configured: calls.append(configured) or expected))
    assert admin.create_site_registry() is expected
    assert calls == [tenants]


def test_cli_status_uses_real_factory_with_mock_environment(monkeypatch, capsys):
    admin = module()
    monkeypatch.setattr(admin, 'load_environment', lambda: None)
    monkeypatch.setenv('PYTHONCONTENT_DATABASE_BACKEND', 'mock')
    monkeypatch.setenv('PYTHONCONTENT_TENANTS', '[{"id":"people","name":"People","domains":["people.test"]}]')
    assert admin.main(['--site', 'people', 'status']) == 0
    assert json.loads(capsys.readouterr().out) == {
        'site': 'people', 'backend': 'mock', 'theme': 'editorial',
        'reachable': True, 'documents': 0,
    }
