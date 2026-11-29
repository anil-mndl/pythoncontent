"""Stable content versions and editing conflicts shared by repositories and HTTP."""

import hashlib
import json

from pythoncontent.content_schema import validated_document


class ContentNotFound(Exception):
    """The requested biography does not exist."""


class ContentAlreadyExists(Exception):
    """A biography already owns the requested slug."""


class ContentPreconditionFailed(Exception):
    """The supplied version no longer matches the stored biography."""


def document_etag(data: dict) -> str:
    """Hash the complete canonical validated payload as a quoted strong ETag."""
    canonical = json.dumps(
        validated_document(data), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return '"' + hashlib.sha256(canonical.encode("utf-8")).hexdigest() + '"'
