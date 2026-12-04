# Internal link building for agents

Use the site's own domain and its owner-issued agent key. `biog.com` and
`odssf.com` have separate databases and credentials. Never include a key in a
URL, content, source citation, or committed file. Discovery and validation require
`content:read`; saving the resulting article or biography requires `content:update`
(or `content:create` for a new document).

## 1. Discover candidates using several query variations

Send an authenticated JSON request:

```http
POST /api/content/link-candidates
Authorization: Bearer <site-agent-key>
Content-Type: application/json
```

```json
{
  "queries": ["Charlie Munger", "Charles Thomas Munger", "Benjamin Graham", "Berkshire Hathaway"],
  "types": ["biography", "article"],
  "source": {"kind": "biography", "slug": "warren-buffett"},
  "limit": 10
}
```

Supply 1–10 query strings, up to 256 characters each. Types default to biography
and article; product is available explicitly. The result limit is 1–50, default
10. Source is optional and excludes self-links; it can describe an unpublished or
new draft. The API identity uses `kind` and `slug`, rather than PHP's `type`/ID.

The API searches names, SEO titles, humanized slugs, known legacy URL/UUID aliases,
explicit full-name/alias facts, tags/native keywords, explicit ticker facts when
available, summaries, and content text. Exact names/titles rank above aliases,
keywords, summaries and incidental body mentions. Phrase and reordered-token
matches are case-insensitive and Unicode-aware. Percent and underscore are literal.
The agent supplies name/topic variations; the service does not generate synonyms.

The response contains `count`, `results`, and `unmatched_queries`. Each candidate
includes `kind`, `slug`, `title`, `url`, `path`, `summary`, `snippet`,
`suggested_anchor`, `matched_on`, `matched_queries`, dates, keywords and categories.
Use snippets and full target content to judge relevance. `suggested_anchor` is the
target title, not an instruction to rewrite the source paragraph.

`unmatched_queries` means no returned candidate represents that query. A match
may have been displaced by the shared limit; retry an important variation alone.
Results are deduplicated across queries and content types. Discovery uses the
cached published catalog and may temporarily lag edits made outside this API.

## 2. Inspect and validate the selected targets

Read full content with `GET /api/content/{kind}/{slug}` when a snippet is not
enough. Choose contextual links; do not invent destination slugs or link to a page
solely because it mentions the same word.

Immediately before publishing, send the selected identities and discovered URLs:

```http
POST /api/content/validate-links
Authorization: Bearer <site-agent-key>
Content-Type: application/json
```

```json
{
  "source": {"kind": "biography", "slug": "warren-buffett"},
  "targets": [
    {"kind": "biography", "slug": "charlie-munger", "url": "https://biog.com/biography/charlie-munger"}
  ]
}
```

This example illustrates the payload; use identities actually returned by discovery.
Up to 100 targets can be validated. The response includes `all_valid` and one result
per target. Valid results contain the current canonical `url`/`path` and
`url_changed`. Invalid results report `not_found`, `not_linkable`, or `self_link`.
Unpublished targets are absent from public repositories and return `not_found`.
Public legacy records with missing/empty approved bodies return `not_linkable`,
even if the frontend can display a generated placeholder or summary fallback.

Validation reads current data once per request. It never fetches the supplied URL
or substitutes a different target based on that URL. API identities are immutable
through ordinary API writes; external native renames can change a slug, requiring
new discovery. Validation is a point-in-time check, not a lock on the destination.

## 3. Save contextual links while preserving existing content

1. GET the source document with `Accept-Encoding: identity` so proxies preserve
   its strong, quoted `ETag`. Keep that value unchanged.
2. Insert selected relative canonical paths into `sections[].links`:

```json
{
  "paragraph": 0,
  "start": 0,
  "end": 14,
  "url": "/biography/charlie-munger"
}
```

The offset example applies to a paragraph beginning `Charlie Munger`. Offsets are
zero-based Unicode character positions, with an exclusive end; they are not PHP
UTF-8 byte offsets. Compute them from the actual, unchanged paragraph. Preserve
existing anchors, sort links by paragraph/start, and avoid overlapping spans.

3. PATCH `/api/content/{kind}/{slug}` with the complete modified `sections` array
   and `If-Match: <the quoted ETag>`. Arrays are replaced in full. Preserve other
   sections, paragraphs, and source links.
4. If the API returns 412, re-read and reconcile; do not blindly retry. Missing
   `If-Match` returns 428. Invalid payloads return 422. Verify the published page
   and each internal destination after a successful edit.

Discovery and validation are read-only POST operations and return `Cache-Control:
no-store`. Their JSON request/response models are published in `/openapi.json` and
the workflow is advertised through `/api/agent/instructions`.
