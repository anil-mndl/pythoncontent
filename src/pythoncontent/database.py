"""Repositories for complete typed JSON documents. Mock storage is the default."""

from collections.abc import Callable
from dataclasses import dataclass, field
import re
from threading import RLock
from typing import Any, Protocol, get_args
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import delete, func, literal_column, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from pythoncontent.catalog import CatalogPage, CategoryCount, SortOrder, card_payload, search_terms, searchable_text
from pythoncontent.content_schema import ContentKind, validated_document
from pythoncontent.content_versions import ContentAlreadyExists, ContentNotFound, ContentPreconditionFailed, document_etag
from pythoncontent.models import ContentAlias, Document

# Literal keys keep lookup/upsert expressions identical to the JSONB indexes,
# including when PostgreSQL reuses a prepared statement's generic plan.
_KIND = Document.data[literal_column("'kind'")].astext
_SLUG = Document.data[literal_column("'slug'")].astext
_CATEGORY = Document.data[literal_column("'category'")].astext
_NAME = Document.data[literal_column("'name'")].astext
_TITLE = func.coalesce(Document.data[literal_column("'title'")].astext, _NAME, "")
_SUMMARY = Document.data[literal_column("'summary'")].astext


def _validate_summary_options(kind, query, page, page_size):
    if kind is not None:
        _validate_kind(kind)
    if not isinstance(query, str):
        raise ValueError("Search query must be text")
    if type(page) is not int or page < 1 or page > 1_000_000:
        raise ValueError("Page must be between 1 and 1000000")
    if type(page_size) is not int or not 1 <= page_size <= 100:
        raise ValueError("Page size must be between 1 and 100")


def _validate_alias_path(path):
    if (not isinstance(path, str) or not 1 <= len(path) <= 2048
            or not path.startswith("/") or path.startswith("//")
            or "\\" in path or any(ord(character) < 32 or ord(character) == 127 for character in path)):
        raise ValueError("Alias must be a relative absolute path of at most 2048 characters")


def _validate_alias_target(kind, slug):
    _validate_kind(kind)
    if not isinstance(slug, str) or re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", slug) is None:
        raise ValueError("Alias target must be a valid content slug")


def _summary_page(items, total, page, page_size):
    return {"items": items, "total": total, "page": page, "pages": (total + page_size - 1) // page_size}


def _validate_tenant_id(tenant_id: str) -> None:
    if not isinstance(tenant_id, str) or re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", tenant_id) is None:
        raise ValueError("Tenant ID must match ^[a-z][a-z0-9_-]{0,62}$")


def _validate_kind(kind: ContentKind) -> None:
    if not isinstance(kind, str) or kind not in get_args(ContentKind):
        raise ValueError("Unknown content kind")


def _validated_biography(data: dict[str, Any]) -> dict[str, Any]:
    payload = validated_document(data)
    if payload["kind"] != "biography":
        raise ValueError("Biography operations require a biography payload")
    return payload


class ContentRepository(Protocol):
    backend: str

    def ping(self) -> bool: ...
    def for_tenant(self, tenant_id: str) -> "ContentRepository": ...
    def get_content(self, kind: ContentKind, slug: str) -> dict[str, Any] | None: ...
    def list_content(self, kind: ContentKind | None = None) -> list[dict[str, Any]]: ...
    def list_content_summaries(self, kind: ContentKind | None = None, query: str = "", page: int = 1, page_size: int = 20) -> dict[str, Any]: ...
    def delete_content(self, kind: ContentKind, slug: str, expected_etag: str) -> None: ...
    def get_alias(self, path: str) -> dict[str, str] | None: ...
    def create_content(self, data: dict[str, Any]) -> dict[str, Any]: ...
    def replace_content(self, kind: ContentKind, slug: str, data: dict[str, Any], expected_etag: str) -> dict[str, Any]: ...
    def get_by_slug(self, slug: str) -> dict[str, Any] | None: ...
    def list_documents(self) -> list[dict[str, Any]]: ...
    def save(self, data: dict[str, Any]) -> None: ...
    def create(self, data: dict[str, Any]) -> dict[str, Any]: ...
    def replace(self, slug: str, data: dict[str, Any], expected_etag: str) -> dict[str, Any]: ...
    def category_counts(self) -> list[CategoryCount]: ...
    def browse(self, *, query: str = "", category: str | None = None,
               page: int = 1, page_size: int = 6, sort: SortOrder = "name") -> CatalogPage: ...


@dataclass
class MockDatabase:
    """Complete in-memory records, reset on restart; reads and writes are isolated."""

    documents: dict[UUID, dict[str, Any]] = field(default_factory=dict)
    tenant_id: str = "default"
    backend: str = field(default="mock", init=False)
    _lock: Any = field(default_factory=RLock, init=False, repr=False, compare=False)
    _tenants: dict[str, dict[UUID, dict[str, Any]]] = field(default_factory=dict, init=False, repr=False, compare=False)
    _aliases: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict, init=False, repr=False, compare=False)

    def __post_init__(self):
        _validate_tenant_id(self.tenant_id)
        self.documents = {id:validated_document(data) for id, data in self.documents.items()}
        identities = [(data["kind"], data["slug"]) for data in self.documents.values()]
        if len(set(identities)) != len(identities):
            raise ValueError("Content kind and slug pairs must be unique")
        self._tenants[self.tenant_id] = self.documents

    def for_tenant(self, tenant_id: str) -> "MockDatabase":
        _validate_tenant_id(tenant_id)
        with self._lock:
            if tenant_id == self.tenant_id:
                return self
            view = MockDatabase(tenant_id=tenant_id)
            view._tenants = self._tenants
            view._lock = self._lock
            view._aliases = self._aliases
            view.documents = self._tenants.setdefault(tenant_id, {})
            return view

    def ping(self) -> bool:
        return True

    def get_alias(self, path: str) -> dict[str, str] | None:
        _validate_alias_path(path)
        with self._lock:
            alias = self._aliases.get(self.tenant_id, {}).get(path)
            return dict(alias) if alias is not None else None

    def save_alias(self, path: str, kind: ContentKind, slug: str) -> None:
        _validate_alias_path(path)
        _validate_alias_target(kind, slug)
        with self._lock:
            self._aliases.setdefault(self.tenant_id, {})[path] = {"kind": kind, "slug": slug}

    def delete_content(self, kind: ContentKind, slug: str, expected_etag: str) -> None:
        _validate_kind(kind)
        with self._lock:
            for id, current in self.documents.items():
                if (current["kind"], current["slug"]) == (kind, slug):
                    if document_etag(current) != expected_etag:
                        raise ContentPreconditionFailed(slug)
                    del self.documents[id]
                    return
            raise ContentNotFound(slug)

    def list_content_summaries(self, kind: ContentKind | None = None, query: str = "", page: int = 1, page_size: int = 20) -> dict[str, Any]:
        _validate_summary_options(kind, query, page, page_size)
        terms = search_terms(query)
        with self._lock:
            items = [{"kind": data["kind"], "slug": data["slug"],
                      "title": data.get("title", data.get("name", "")),
                      "category": data.get("category", ""), "summary": data.get("summary", "")}
                     for data in self.documents.values() if kind is None or data["kind"] == kind]
        items = [item for item in items if all(term in " ".join(item.values()).casefold() for term in terms)]
        items.sort(key=lambda item: (item["title"].casefold(), item["kind"], item["slug"]))
        offset = (page - 1) * page_size
        return _summary_page(items[offset:offset + page_size], len(items), page, page_size)

    def _document_id(self, slug: str, kind: ContentKind = "biography") -> UUID:
        # Preserve legacy IDs for the default tenant and namespace all new tenants.
        namespace = "pythoncontent" if self.tenant_id == "default" else f"pythoncontent:tenant:{self.tenant_id}"
        return uuid5(NAMESPACE_URL, f"{namespace}:{kind}:{slug}")

    def get_by_slug(self, slug: str) -> dict[str, Any] | None:
        return self.get_content("biography", slug)

    def get_content(self, kind: ContentKind, slug: str) -> dict[str, Any] | None:
        _validate_kind(kind)
        with self._lock:
            for data in self.documents.values():
                if data["kind"] == kind and data["slug"] == slug:
                    return validated_document(data)
        return None

    def list_documents(self) -> list[dict[str, Any]]:
        return self.list_content("biography")

    def list_content(self, kind: ContentKind | None = None) -> list[dict[str, Any]]:
        if kind is not None:
            _validate_kind(kind)
        with self._lock:
            return [validated_document(data) for data in self.documents.values()
                    if kind is None or data["kind"] == kind]

    def link_discovery(self):
        from pythoncontent.link_discovery import LinkDiscovery
        with self._lock:
            aliases = [dict(target, path=path) for path, target in self._aliases.get(self.tenant_id, {}).items()]
            return LinkDiscovery(self.list_content(), aliases=aliases)

    def category_counts(self) -> list[CategoryCount]:
        counts: dict[str, int] = {}
        with self._lock:
            for data in self.documents.values():
                if data["kind"] != "biography":
                    continue
                counts[data["category"]] = counts.get(data["category"], 0) + 1
        return [CategoryCount(name,count) for name,count in sorted(counts.items(),key=lambda item:item[0].casefold())]

    def browse(self, *, query: str = "", category: str | None = None,
               page: int = 1, page_size: int = 6, sort: SortOrder = "name") -> CatalogPage:
        terms = search_terms(query)
        with self._lock:
            matches = [data for data in self.documents.values()
                       if data["kind"] == "biography"
                       and (category is None or data["category"] == category)
                       and all(term in searchable_text(data) for term in terms)]
        matches.sort(key=lambda data:(data["name"].casefold(),data["slug"]), reverse=sort == "name_desc")
        offset = (page - 1) * page_size
        return CatalogPage([card_payload(data) for data in matches[offset:offset+page_size]],len(matches),page,page_size)

    def save(self, data: dict[str, Any]) -> None:
        payload = validated_document(data)
        with self._lock:
            id = next(
                (id for id, current in self.documents.items()
                 if (current["kind"], current["slug"]) == (payload["kind"], payload["slug"])),
                self._document_id(payload["slug"], payload["kind"]),
            )
            self.documents[id] = payload

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.create_content(_validated_biography(data))

    def create_content(self, data: dict[str, Any]) -> dict[str, Any]:
        payload = validated_document(data)
        with self._lock:
            if any((current["kind"], current["slug"]) == (payload["kind"], payload["slug"])
                   for current in self.documents.values()):
                raise ContentAlreadyExists(payload["slug"])
            id = self._document_id(payload["slug"], payload["kind"])
            self.documents[id] = payload
        return validated_document(payload)

    def replace(self, slug: str, data: dict[str, Any], expected_etag: str) -> dict[str, Any]:
        return self.replace_content("biography", slug, _validated_biography(data), expected_etag)

    def replace_content(self, kind: ContentKind, slug: str, data: dict[str, Any], expected_etag: str) -> dict[str, Any]:
        _validate_kind(kind)
        payload = validated_document(data)
        if (payload["kind"], payload["slug"]) != (kind, slug):
            raise ValueError("Payload kind and slug must match the requested content")
        with self._lock:
            for id, current in self.documents.items():
                if current["kind"] == kind and current["slug"] == slug:
                    if document_etag(current) != expected_etag:
                        raise ContentPreconditionFailed(slug)
                    self.documents[id] = payload
                    return validated_document(payload)
            raise ContentNotFound(slug)


@dataclass
class PostgresDatabase:
    """One JSONB row per content document; the caller supplies a session factory."""

    session_factory: Callable[[], Session]
    tenant_id: str = "default"
    backend: str = field(default="postgres", init=False)

    def __post_init__(self):
        _validate_tenant_id(self.tenant_id)

    def for_tenant(self, tenant_id: str) -> "PostgresDatabase":
        return PostgresDatabase(self.session_factory, tenant_id=tenant_id)

    def ping(self) -> bool:
        with self.session_factory() as session:
            return session.scalar(select(literal_column("1"))) == 1

    def get_alias(self, path: str) -> dict[str, str] | None:
        _validate_alias_path(path)
        statement = select(func.jsonb_build_object("kind", ContentAlias.kind, "slug", ContentAlias.slug)).where(
            ContentAlias.tenant_id == self.tenant_id, ContentAlias.path == path,
        )
        with self.session_factory() as session:
            result = session.scalar(statement)
        return dict(result) if result is not None else None

    def save_alias(self, path: str, kind: ContentKind, slug: str) -> None:
        _validate_alias_path(path)
        _validate_alias_target(kind, slug)
        statement = insert(ContentAlias).values(tenant_id=self.tenant_id, path=path, kind=kind, slug=slug)
        statement = statement.on_conflict_do_update(
            index_elements=[ContentAlias.tenant_id, ContentAlias.path],
            set_={"kind": statement.excluded.kind, "slug": statement.excluded.slug},
        )
        with self.session_factory() as session:
            with session.begin():
                session.execute(statement)

    def delete_content(self, kind: ContentKind, slug: str, expected_etag: str) -> None:
        _validate_kind(kind)
        conditions = [Document.tenant_id == self.tenant_id, _KIND == kind, _SLUG == slug]
        with self.session_factory() as session:
            with session.begin():
                row = session.execute(select(Document.id, Document.data).where(*conditions).with_for_update()).first()
                if row is None:
                    raise ContentNotFound(slug)
                id, current = row
                if document_etag(current) != expected_etag:
                    raise ContentPreconditionFailed(slug)
                session.execute(delete(Document).where(Document.id == id, *conditions))

    def list_content_summaries(self, kind: ContentKind | None = None, query: str = "", page: int = 1, page_size: int = 20) -> dict[str, Any]:
        _validate_summary_options(kind, query, page, page_size)
        conditions = [Document.tenant_id == self.tenant_id]
        if kind is not None:
            conditions.append(_KIND == kind)
        search_text = func.concat_ws(" ", _KIND, _SLUG, _TITLE, _CATEGORY, _SUMMARY)
        conditions.extend(search_text.icontains(term, autoescape=True, escape="/") for term in search_terms(query))
        projection = func.jsonb_build_object("kind", _KIND, "slug", _SLUG, "title", _TITLE,
                                             "category", _CATEGORY, "summary", _SUMMARY)
        statement = select(projection).where(*conditions).order_by(func.lower(_TITLE), _KIND, _SLUG).offset((page - 1) * page_size).limit(page_size)
        with self.session_factory() as session:
            total = session.scalar(select(func.count()).select_from(Document).where(*conditions))
            items = [dict(item) for item in session.scalars(statement)]
        return _summary_page(items, total, page, page_size)

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.create_content(_validated_biography(data))

    def create_content(self, data: dict[str, Any]) -> dict[str, Any]:
        payload = validated_document(data)
        statement = insert(Document).values(id=uuid4(), tenant_id=self.tenant_id, data=payload).on_conflict_do_nothing(
            index_elements=[Document.tenant_id, _KIND.self_group(), _SLUG.self_group()],
        ).returning(Document.id)
        with self.session_factory() as session:
            with session.begin():
                if session.scalar(statement) is None:
                    raise ContentAlreadyExists(payload["slug"])
        return validated_document(payload)

    def replace(self, slug: str, data: dict[str, Any], expected_etag: str) -> dict[str, Any]:
        return self.replace_content("biography", slug, _validated_biography(data), expected_etag)

    def replace_content(self, kind: ContentKind, slug: str, data: dict[str, Any], expected_etag: str) -> dict[str, Any]:
        _validate_kind(kind)
        payload = validated_document(data)
        if (payload["kind"], payload["slug"]) != (kind, slug):
            raise ValueError("Payload kind and slug must match the requested content")
        statement = select(Document.id, Document.data).where(
            Document.tenant_id == self.tenant_id, _KIND == kind, _SLUG == slug,
        ).with_for_update()
        with self.session_factory() as session:
            with session.begin():
                row = session.execute(statement).first()
                if row is None:
                    raise ContentNotFound(slug)
                id, current = row
                if document_etag(current) != expected_etag:
                    raise ContentPreconditionFailed(slug)
                session.execute(update(Document).where(
                    Document.id == id, Document.tenant_id == self.tenant_id, _KIND == kind, _SLUG == slug,
                ).values(data=payload))
        return validated_document(payload)

    def get_by_slug(self, slug: str) -> dict[str, Any] | None:
        return self.get_content("biography", slug)

    def get_content(self, kind: ContentKind, slug: str) -> dict[str, Any] | None:
        _validate_kind(kind)
        statement = select(Document.data).where(
            Document.tenant_id == self.tenant_id,
            _KIND == kind,
            _SLUG == slug,
        )
        with self.session_factory() as session:
            data = session.scalar(statement)
        return validated_document(data) if data is not None else None

    def list_documents(self) -> list[dict[str, Any]]:
        return self.list_content("biography")

    def list_content(self, kind: ContentKind | None = None) -> list[dict[str, Any]]:
        if kind is not None:
            _validate_kind(kind)
        statement = select(Document.data).where(Document.tenant_id == self.tenant_id)
        if kind is not None:
            statement = statement.where(_KIND == kind)
        with self.session_factory() as session:
            return [validated_document(data) for data in session.scalars(statement)]

    def category_counts(self) -> list[CategoryCount]:
        statement = select(_CATEGORY, func.count()).where(Document.tenant_id == self.tenant_id, _KIND == "biography").group_by(_CATEGORY).order_by(func.lower(_CATEGORY))
        with self.session_factory() as session:
            return [CategoryCount(name,count) for name,count in session.execute(statement)]

    def browse(self, *, query: str = "", category: str | None = None,
               page: int = 1, page_size: int = 6, sort: SortOrder = "name") -> CatalogPage:
        conditions = [Document.tenant_id == self.tenant_id, _KIND == "biography"]
        if category is not None:
            conditions.append(_CATEGORY == category)
        # Only the biography's own fields are searched, never related-card snapshots.
        text_fields = [Document.data[literal_column(repr(key))].astext
                       for key in ("name", "category", "subtitle", "summary", "role", "intro")]
        nested_paths = ("$.facts[*].value", "$.facts[*].values[*]", "$.sections[*].title", "$.sections[*].paragraphs[*]")
        nested_fields = []
        for path in nested_paths:
            values = func.jsonb_array_elements_text(
                func.jsonb_path_query_array(Document.data,literal_column(repr(path)))
            ).table_valued("value")
            nested_fields.append(
                select(func.string_agg(values.c.value, " "))
                .select_from(values).correlate(Document).scalar_subquery()
            )
        search_text = func.concat_ws(" ",*text_fields,*nested_fields)
        conditions.extend(search_text.icontains(term,autoescape=True,escape="/") for term in search_terms(query))
        order = [func.lower(_NAME), _SLUG]
        if sort == "name_desc":
            order = [expression.desc() for expression in order]
        card_fields = []
        for key in ("slug", "name", "category", "subtitle", "summary", "cover"):
            card_fields.extend([key,Document.data[literal_column(repr(key))]])
        statement = select(func.jsonb_build_object(*card_fields)).where(*conditions).order_by(*order).offset((page-1)*page_size).limit(page_size)
        with self.session_factory() as session:
            total = session.scalar(select(func.count()).select_from(Document).where(*conditions))
            items = [card_payload(data) for data in session.scalars(statement)]
        return CatalogPage(items,total,page,page_size)

    def save(self, data: dict[str, Any]) -> None:
        payload = validated_document(data)
        statement = insert(Document).values(id=uuid4(), tenant_id=self.tenant_id, data=payload)
        statement = statement.on_conflict_do_update(
            index_elements=[Document.tenant_id, _KIND.self_group(), _SLUG.self_group()],
            set_={"data":statement.excluded.data},
        )
        with self.session_factory() as session:
            with session.begin():
                session.execute(statement)
