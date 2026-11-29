"""Shared catalog matching, category URLs, and pagination for both repositories."""

from dataclasses import dataclass
import re
from typing import Literal

from pythoncontent.content_schema import BiographyCard

SortOrder = Literal["name", "name_desc"]
PAGE_SIZE = 6


def category_slug(name: str) -> str:
    # Keep familiar title-cased category URLs short. Other labels retain their
    # exact UTF-8 identity, so punctuation, casing, and Unicode cannot collide.
    if re.fullmatch(r"[A-Z][a-z0-9]*(?: [A-Z][a-z0-9]*)*", name):
        return name.lower().replace(" ", "-")
    prefix = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-") or "category"
    return f"{prefix}--{name.encode('utf-8').hex()}"


def search_terms(query: str) -> list[str]:
    return query.strip().casefold().split()


def searchable_text(document: dict) -> str:
    values = [document[key] for key in ("name", "category", "subtitle", "summary", "role", "intro")]
    for fact in document["facts"]:
        values.extend([fact["value"]] if "value" in fact else fact["values"])
    for section in document["sections"]:
        values.extend([section["title"], *section["paragraphs"]])
    return " ".join(values).casefold()


def card_payload(document: dict) -> dict:
    fields = BiographyCard.model_fields
    return BiographyCard.model_validate({key:document[key] for key in fields}).model_dump(mode="json")


@dataclass(frozen=True)
class CategoryCount:
    name: str
    count: int

    @property
    def slug(self) -> str:
        return category_slug(self.name)


@dataclass(frozen=True)
class CatalogPage:
    items: list[dict]
    total: int
    page: int
    page_size: int

    @property
    def pages(self) -> int:
        return max(1, (self.total + self.page_size - 1) // self.page_size)

    @property
    def start(self) -> int:
        return (self.page - 1) * self.page_size + 1 if self.items else 0

    @property
    def end(self) -> int:
        return self.start + len(self.items) - 1 if self.items else 0


def pagination_numbers(page: CatalogPage) -> list[int | None]:
    numbers = sorted({1, page.pages, *range(max(1,page.page-2),min(page.pages,page.page+2)+1)})
    output = []
    for number in numbers:
        if output and number - output[-1] > 1:
            output.append(None)
        output.append(number)
    return output
