"""Complete JSON content records; no runtime joins or fixture assembly."""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from pythoncontent.content_schema import validated_document

BIOGRAPHIES = tuple(
    validated_document(document)
    for document in json.loads(
        (Path(__file__).parent / "content_documents.json").read_text(encoding="utf-8")
    )
)


def sample_documents() -> dict[UUID, dict[str, Any]]:
    return {
        uuid5(NAMESPACE_URL, f"pythoncontent:biography:{item['slug']}"): deepcopy(item)
        for item in BIOGRAPHIES
    }


def sample_type_documents() -> dict[UUID, dict[str, Any]]:
    """Separate article/product examples, leaving the biography fixtures intact."""
    examples = json.loads(
        (Path(__file__).parent / "content_type_examples.json").read_text(encoding="utf-8")
    )
    return {
        uuid5(NAMESPACE_URL, f"pythoncontent:{item['kind']}:{item['slug']}"): validated_document(item)
        for item in examples
    }
