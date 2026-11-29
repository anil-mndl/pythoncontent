from copy import deepcopy

from fastapi.testclient import TestClient

from pythoncontent.database import MockDatabase
from pythoncontent.main import app
from pythoncontent.mock_data import sample_documents


def elon_record():
    return next((id, data) for id, data in sample_documents().items() if data["slug"] == "elon-musk")


def test_each_fixture_is_a_complete_serializable_render_document():
    import json
    for data in sample_documents().values():
        assert data["schema_version"] == 1
        assert data["kind"] == "biography"
        assert data["reading_minutes"] > 0
        assert data["seo"]["title"]
        assert data["cover"]["kind"] == "monogram"
        assert len(data["related"]) == 3
        assert json.loads(json.dumps(data)) == data
        assert all(item["slug"] != data["slug"] for item in data["related"])


def test_detail_renders_related_cards_from_only_its_own_record(monkeypatch):
    id, document = elon_record()
    monkeypatch.setattr(app.state, "database", MockDatabase(documents={id:document}))
    with TestClient(app) as client:
        page = client.get("/biography/elon-musk")
        assert page.status_code == 200
        assert 'data-biography="Stevie Wonder"' in page.text
        assert 'data-biography="Jane Pauley"' in page.text
        assert "University of Pennsylvania" in page.text
        assert client.get("/biography/stevie-wonder").status_code == 404


def test_detail_uses_one_repository_lookup_without_listing(monkeypatch):
    _, document = elon_record()
    class OnlyDocumentStore:
        backend = "mock"
        calls = []
        def for_tenant(self, tenant_id):
            assert tenant_id == "default"
            return self
        def get_by_slug(self, slug):
            self.calls.append(slug)
            return deepcopy(document)
        def list_documents(self):
            raise AssertionError("Detail page must not load the collection")
    store = OnlyDocumentStore()
    monkeypatch.setattr(app.state, "database", store)
    with TestClient(app) as client:
        response = client.get("/biography/elon-musk")
        assert response.status_code == 200
        assert store.calls == ["elon-musk"]


def test_json_endpoint_returns_the_same_complete_record(monkeypatch):
    id, document = elon_record()
    monkeypatch.setattr(app.state, "database", MockDatabase(documents={id:document}))
    with TestClient(app) as client:
        response = client.get("/api/biographies/elon-musk")
        assert response.status_code == 200
        assert response.json() == document
        assert client.get("/api/biographies/missing").status_code == 404


def test_mock_repository_replaces_whole_documents_without_aliasing():
    id, document = elon_record()
    store = MockDatabase(documents={id:document})
    read = store.get_by_slug("elon-musk")
    read["facts"][0]["value"] = "changed in caller"
    assert store.get_by_slug("elon-musk")["facts"][0]["value"] == "June 28, 1971"
    replacement = deepcopy(document)
    replacement["facts"] = [{"label":"Replacement", "value":"A new complete document"}]
    store.save(replacement)
    replacement["facts"][0]["value"] = "changed after save"
    assert store.get_by_slug("elon-musk")["facts"] == [{"label":"Replacement", "value":"A new complete document"}]
    assert len(store.list_documents()) == 1


def test_document_validation_rejects_incomplete_or_unsafe_payloads():
    import pytest
    from pydantic import ValidationError
    from pythoncontent.content_schema import BiographyDocument
    _, document = elon_record()
    for change in (
        {"schema_version":99}, {"sections":[]},
        {"facts":[{"label":"Ambiguous", "value":"one", "values":["two"]}]},
        {"sources":[{"name":"Unsafe link", "url":"javascript:alert(1)"}]},
        {"related":[{**document["related"][0], "slug":"elon-musk"}]},
    ):
        with pytest.raises(ValidationError):
            BiographyDocument.model_validate({**document, **change})
    with pytest.raises(ValidationError):
        BiographyDocument.model_validate({key:value for key,value in document.items() if key != "related"})


def test_postgres_repository_reads_one_payload_without_joins():
    from sqlalchemy.dialects import postgresql
    from pythoncontent.database import PostgresDatabase
    _, document = elon_record()
    class Session:
        calls = []
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def scalar(self, statement):
            self.calls.append(statement)
            return deepcopy(document)
    session = Session()
    store = PostgresDatabase(session_factory=lambda:session)
    assert store.get_by_slug("elon-musk") == document
    assert len(session.calls) == 1
    compiled = session.calls[0].compile(dialect=postgresql.dialect())
    assert "SELECT documents.data" in str(compiled)
    assert " JOIN " not in str(compiled)
    assert "elon-musk" in compiled.params.values()


def test_postgres_schema_indexes_kind_and_slug_inside_jsonb():
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable
    from pythoncontent.models import Document
    table = str(CreateTable(Document.__table__).compile(dialect=postgresql.dialect()))
    assert "data JSONB NOT NULL" in table
    assert "FOREIGN KEY" not in table
    indexes = " ".join(str(CreateIndex(index).compile(dialect=postgresql.dialect())) for index in Document.__table__.indexes)
    assert "CREATE UNIQUE INDEX" in indexes
    assert "'kind'" in indexes
    assert "'slug'" in indexes


def test_postgres_save_replaces_one_jsonb_payload_atomically():
    from sqlalchemy.dialects import postgresql
    from pythoncontent.database import PostgresDatabase
    _, document = elon_record()
    class Session:
        calls = []
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def begin(self): return self
        def execute(self, statement): self.calls.append(statement)
    session = Session()
    PostgresDatabase(session_factory=lambda:session).save(document)
    assert len(session.calls) == 1
    compiled = session.calls[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "ON CONFLICT (tenant_id, (data ->>" in sql
    assert "DO UPDATE SET data =" in sql
    assert " JOIN " not in sql
    assert document in compiled.params.values()


def test_cover_and_seo_render_from_the_record(monkeypatch):
    id, document = elon_record()
    document["cover"] = {"kind":"image", "src":"/static/example.jpg", "alt":"A portrait from the document"}
    document["seo"] = {"title":"Document SEO title", "description":"Document meta description"}
    document["reading_minutes"] = 8
    monkeypatch.setattr(app.state, "database", MockDatabase(documents={id:document}))
    with TestClient(app) as client:
        page = client.get("/biography/elon-musk").text
        assert '<title>Document SEO title</title>' in page
        assert 'content="Document meta description"' in page
        assert 'src="/static/example.jpg" alt="A portrait from the document"' in page
        assert "8 min read" in page


def test_sections_cannot_collide_with_generated_heading_anchors():
    import pytest
    from pydantic import ValidationError
    from pythoncontent.content_schema import BiographyDocument
    _, document = elon_record()
    document["sections"] = [
        {"id":"career", "title":"Career", "paragraphs":["First section"]},
        {"id":"heading-career", "title":"Another section", "paragraphs":["Second section"]},
    ]
    with pytest.raises(ValidationError):
        BiographyDocument.model_validate(document)
