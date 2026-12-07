# pythoncontent

Standalone FastAPI project at `/Users/elixir/Developer/pythoncontent`. Python
code lives in `src/pythoncontent/`. The homepage, catalog, search, category, and biography detail pages use Jinja2
templates and locally compiled Tailwind CSS. Content detail pages select a
biography, article, or product template using the content's `kind`.

## Current local preview: ODSSF

The local `.env.pythoncontent` selects the **odssf** theme (the editorial design
with ODSSF's original publisher code) and PostgreSQL
**`odssf-dev`**. The active source is **`odssf_new.sql`**, the newer native Laravel
dump: 4,010 biographies, 79 articles and three static pages, with original content,
version, fact, category and image relationships. Existing biography URLs are
preserved by the repository's canonical slug and legacy alias handling.

All 33 source tables and 30,151 rows are archived exactly in local PostgreSQL
`odssf_new_20261201`, schema `odssf_source`; row counts and checksums were verified
after reconnecting. The app uses the original eight site tables in `odssf-dev`,
without JSONB document storage. Account records stay in the private local archive;
the app copy omits accounts and clears content author foreign keys. Agent API key
storage remains separate from the content import.

The older `odssf.sql` import and its Yii conversion are historical. The previous
Biog local environment remains in the ignored `.env.biog-local-backup-20261201`.
Both SQL dumps, private environment files, and migration reports are Git-ignored.
Reports are under `docs/pythoncontent/`.

The dump supplies image references, not image files. Tested `twsl.prod` S3 URLs
currently deny public access (HTTP 403); those portraits still require usable
public assets. Imported text, facts and dates do not depend on that image access.

Start the local site with the command below and open http://127.0.0.1:8001/.

## Per-domain databases, themes, and agent API

One application now hosts two independently configured sites: Biog uses its
existing DigitalOcean PostgreSQL database and editorial theme; People uses a
separate local PostgreSQL database/login and modern theme. The schemas and content
contracts are identical. Biog reads 1,674 published biographies and two policy articles; People has
nine public samples in the same relational structure. See [multisite setup](docs/pythoncontent/multitenancy.md),
[DigitalOcean runtime and migration](docs/pythoncontent/digitalocean.md) and
[agent key management and content API](docs/pythoncontent/agent-api.md).
`/health` reports `postgres` and checks the actual connection. No admin UI is used.

## Setup

From the project folder:

```sh
cd /Users/elixir/Developer/pythoncontent
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock.txt
python -m pip install --no-deps -e .
```

## Run

```sh
cd /Users/elixir/Developer/pythoncontent
.venv/bin/python -m uvicorn pythoncontent.main:app --host 127.0.0.1 --port 8001
```

Launch from this folder so `.env.pythoncontent` is loaded. Add `--reload` for
local development when automatic restarts are useful.

- Biog / editorial: http://biog.localhost:8001/ (also http://127.0.0.1:8001/)
- People / modern: http://people.localhost:8001/
- Biography index: http://127.0.0.1:8001/biography
- Search: http://127.0.0.1:8001/search?q=physics
- Category directory: http://127.0.0.1:8001/categories
- Example category: http://127.0.0.1:8001/category/music
- Topics: http://127.0.0.1:8001/tags
- Example topic: http://127.0.0.1:8001/tag/performance
- Linked facts: http://127.0.0.1:8001/bio/occupations/entrepreneur
- Videos: http://127.0.0.1:8001/biography/elon-musk/video
- Timeline: http://127.0.0.1:8001/biography/elon-musk/timeline
- Images: http://127.0.0.1:8001/biography/elon-musk/images
- About and contact: http://127.0.0.1:8001/about and http://127.0.0.1:8001/contact
- Example biography: http://127.0.0.1:8001/biography/stevie-wonder
- Migrated policy article: http://127.0.0.1:8001/article/privacy-policy
- Article/product mock examples are available when using explicit mock mode.
- API documentation: http://127.0.0.1:8001/docs
- Health check: http://127.0.0.1:8001/health

The configured health response is `{"status":"ok","database":"postgres"}`. Port 8001 allows
the Python API and the Laravel server on port 8000 to run together.

## Deploy to DigitalOcean App Platform

Use this repository's root as the source directory (`/`), rather than `src` or
`frontend`. The root requirements.txt enables Python detection, constrains the
runtime dependencies to requirements.lock.txt, and installs the package plus its
templates and compiled assets. runtime.txt selects Python 3.12.15. Procfile supplies
one web process, binds all interfaces and uses PORT (8080 by default). One worker
preserves the existing in-memory cache invalidation behavior.

After committing and pushing these files, retry component detection. Select a
Web Service with HTTP port 8080. Use this run command if the UI does not populate
it from Procfile:

```sh
python -m uvicorn pythoncontent.main:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1
```

Set DATABASE_BACKEND=postgres and the site's BIOG_DB_* connection
settings in App Platform environment variables. Store passwords and API keys as
secrets. Configure TENANTS with your actual production domains,
including the assigned ondigitalocean.app hostname. The private local environment
file is ignored by Git and is not uploaded. Configure only sites whose databases
are accessible from the deployed service; People currently uses a database on
this Mac and cannot be deployed using its localhost credentials.

For the current single Biog preview, the attached database already provides
DATABASE_URL. Set DATABASE_BACKEND=postgres and TENANTS to the following value;
a database_env_prefix is unnecessary for this single default site:

```json
[{"id":"default","name":"Biog","domains":["pythoncontent-i67n7.ondigitalocean.app","biog.com","www.biog.com"],"theme":"editorial"}]
```

Set API_KEY as a secret to enable owner key-management operations. Additional
sites should use their own database_env_prefix and isolated credentials as shown
in .env.pythoncontent.example. All application environment variables use the
short names in that example; remove the old application-name prefix when updating
existing environment settings.

Committed CSS is ready to serve; Node is not required for the Python build. After
changing templates or styles, rebuild with npm run build --prefix frontend and
commit the generated CSS before deploying. Deploy one instance while using the
current process-local page cache.

## Content storage

Biog uses the original relational `content` table in DigitalOcean `biog-dev`,
with related `version`, `attribute`, `attributekey`, `image`, `tag` and
`content_tag` tables. The table contains 1,690 biographies, of which 1,674 are
published, plus lookup/media records and two public policy articles.

The former `biog_legacy__` prefix was removed by renaming existing tables,
sequences and constraints in place. IDs, data, indexes and relationships were
preserved; no additional data copy was made. Both sites now use original,
unprefixed table names. Leave `BIOG_DB_TABLE_PREFIX=` and
`PEOPLE_DB_TABLE_PREFIX=` empty.

`LegacyPostgresDatabase` builds the shared theme/API representation in memory
from the newest approved versions and public facts/media. Agent edits update the
original relational rows atomically, with row locking and If-Match checks.
Presentation fields without a native column use individual private attributes
in the existing EAV structure. There is no whole-page documents storage and no
admin interface. Agent credentials remain in the separate agent_api_keys table.

The existing `content_items` table still has its four unrelated records; it is
preserved and inactive. The earlier documents/content_aliases tables are also
unused. Python does not fall back to these tables or sample data on an outage.

Each domain has its own database, credentials, public theme and keys. Biog serves
1,676 public records (1,674 biographies plus two policy articles). People retains
its own nine public samples in the same relational structure. Explicit schema
initialization creates only missing original public-content tables and keys;
requests never create tables or import data.

## Content editing API

The app loads `.env.pythoncontent` from the launch directory. Exported variables
take precedence; the Laravel `.env` is never loaded. A generated local key has been
placed in the ignored `.env.pythoncontent` file. For a fresh checkout, copy
`.env.pythoncontent.example` to `.env.pythoncontent` and set `API_KEY`
to a private random value. Restart the server after changing the file.

Authenticate management and editing requests with `X-API-Key` or `Authorization: Bearer`.
Owner-issued agent keys have explicit read/create/update/delete scopes, expiration,
rotation and revocation. See [agent instructions and key management](docs/pythoncontent/agent-api.md).

Agents can discover internal-link targets with authenticated read-only
`POST /api/content/link-candidates` (up to ten query variations) and recheck current
destinations with `POST /api/content/validate-links` (up to 100 targets). Both use
`content:read`. Discovery ranks names, aliases, keywords, summaries and body matches
across biographies/articles, with products available explicitly. It reuses the
in-memory published catalog without database indexes; validation reads fresh data.
See [the internal-link-building workflow](workflows/internal-link-building.md) for
request examples, result interpretation, link offsets and safe updates.

The [editorial refresh workflow](workflows/editorial-refresh.md) gives a research
agent a complete process for fact-checking, improving and publishing existing
biographies/articles. Invoke it with a site, for example: “Run
`workflows/editorial-refresh.md` for `biog`.” It uses `.env.biog` or `.env.odssf`,
requires `content:read` and `content:update`, and defaults to one substantive
automatic update per run, selecting from up to 20 candidates unchanged for more
than 180 days. Set `publish=false` to prepare a proposal without saving.

Authenticated `GET /api/content/refresh-candidates?stale_days=180&limit=20` ranks
eligible content by imported historical `content.hits`; these are not current
traffic analytics. Unknown popularity/dates are not guessed. Before publishing,
repeat the request with the exact `kind`, `slug` and `fresh=true` to recheck native
eligibility outside the cached catalog, then save with the original strong ETag.
The workflow includes source verification, contextual links, conflict handling
and public-page verification. It requires the new API to be deployed; creating
the workflow does not schedule an agent or change live articles. See the
[workflow catalog](workflows/README.md).

Authenticated `GET /api/wikidata/{qid}` ports Avocado's Wikidata quick-fact
mappings. It returns readable key/value data, biography-ready `facts`, statement
context and warnings for an agent to review. Linked entity labels are fetched in
batches, dates retain precision and quantities retain their units. The endpoint
requires `content:read` and never modifies site content. Apply selected facts
separately with the existing conditional PATCH and `content:update`, preserving
verified facts already on the page. See [Wikidata instructions](workflows/wikidata.md).

`/docs` provides an **Authorize** button and typed schemas for every endpoint.
An unconfigured server returns 503 for protected endpoints; missing or invalid
client keys return 401. Public biography reads and frontend pages need no key.
For additional tenants, authentication uses that tenant's own API-key environment
variable, with no fallback to the default key.

The API supports creating biographies, replacing complete documents, patching
profile fields, and editing facts, sections, sources, related cards, tags, videos,
timeline entries, and image references. Each update validates the resulting complete document and
returns it with its current `ETag`. Existing-document writes require the latest
quoted ETag in `If-Match`: omitted headers return 428 and stale versions return
412. The mock repository compares and writes under a lock; the PostgreSQL
repository compares and writes within a transaction using a row lock.

See [the endpoint reference and curl examples](docs/pythoncontent/editing-api.md).
Changes appear immediately on the public pages and persist in PostgreSQL across
restarts. Only explicit mock mode resets edits on process restart.

## S3 image storage

Covers, related snapshots, and photo galleries can reference S3 object keys in the
same content API representation; durable references live in the original image and attribute tables. Configure the shared bucket and credentials in
`.env.pythoncontent`; Laravel's AWS environment aliases are supported. Authenticated
raw-image uploads create a normalized original plus card/detail WebP variants,
append the gallery entry, optionally set the cover, and clear the tenant page cache.
New objects use tenant-specific namespaces. Default-tenant profiles may reuse
Laravel's flat keys. Stable media routes redirect to public regional S3 URLs or
an optional public bucket/CDN URL. Image delivery needs no AWS credentials and
performs no URL signing; uploads still use authenticated AWS requests.

See [S3 configuration, JSON examples, and upload instructions](docs/pythoncontent/s3-images.md).
Migrated records retain their public legacy S3 URLs. Some URLs return 403 and
display accessible monogram fallbacks. Upload credentials are not configured
locally; fake-client tests do not write to AWS.
With mocked content storage, uploaded objects would survive a restart while their
content references disappear; connect durable PostgreSQL before real editorial uploads.

## Multiple domains, separate databases and themes

`TENANTS` maps exact domains to a stable site ID, namespaced database
credentials, owner key, and allowlisted theme. Biog uses the existing DigitalOcean
`biog-dev` database and editorial theme. People uses a separate local `people-dev`
database, dedicated password-authenticated login, and modern theme. The second
site has nine public sample records for preview. Application relational schemas and
page contexts are identical; no schema change is needed to switch themes.
Available themes are `editorial` (the default), `modern`, `biog`, and `odssf`.

The `odssf` theme reuses the editorial Tailwind stylesheet and is dedicated to
ODSSF. Select `"theme":"odssf"` on that site's `TENANTS` entry. It copies
`laravelcontent/public/themes/odssf/views/` placements: analytics immediately after
the opening body tag; publisher `ca-pub-5776933569691613`, slot `3893930489` below
biography/article text and the modification date; the Prime banner before the
biography facts, Wedding Registry banner after related biographies, and Trade-In
banner in the article sidebar. Original banner files are bundled locally.
Static policy/about pages retain analytics without advertising. The original
automatic-ads include was commented out and remains inactive. No environment
switches or credentials are needed for these theme-owned snippets.

The copied analytics ID `UA-56819284-1` is retired Universal Analytics code;
replace it with the site's GA4 tag for new measurement. ODSSF provider IDs do not
appear in the shared editorial, modern, or Biog themes.
The `biog` theme refreshes the original Biog blue-and-white design with responsive
Tailwind layouts, compact fact links, and the existing biography content and media.
Select it with `"theme":"biog"` on the Biog entry in `TENANTS`; other sites keep
their independently selected themes. Run `npm run build --prefix frontend` after
editing templates or Tailwind sources, and commit the compiled stylesheets.

Repositories, agent-key stores, connection pools and template environments are
isolated per site. Invalid configuration fails before serving; an unavailable
database returns a sanitized 503 without routing to another site's content.
Caching includes the selected theme/version and invalidates only the edited site.
Use one worker/replica with the current process-local cache.

See [configuration, imports, themes, proxy and deployment instructions](docs/pythoncontent/multitenancy.md).
The supplied DigitalOcean role cannot provision another database/login; replacing
People's local credentials with managed database credentials moves that site
without changing its code or content contract.

## Per-site ads and analytics

The Biog theme includes its ads and analytics automatically, with no environment
switches. Each site receives only the code owned by its selected theme. Aliases
of a Biog site share those scripts; Editorial and Modern do not include Biog's IDs.

Provider scripts and IDs live in each theme, not in environment variables or the
content API. The old `*_ADS_HEAD_CODE`, `*_ADS_BODY_CODE`,
`*_ANALYTICS_HEAD_CODE` and `*_ANALYTICS_BODY_CODE` settings are ignored and can be
removed. The old `*_ADS_ENABLED` and `*_ANALYTICS_ENABLED` switches are also
ignored and can be removed. Integration prefixes no longer select provider code.
The shared `_site_integrations_head.html` and `_site_integrations_body.html` hooks
are empty; a theme may override them. Editorial and Modern do not include Biog's IDs.

The Biog theme carries the original PHP publisher `ca-pub-1958422998024560`.
On biography detail pages it places slot `9447185074` below the profile and before
quick facts, slot `7550460105` after biography text, and Multiplex slot `5498177686`
above related biographies. The former link slot uses responsive display markup.
The AdSense library loads once on biography detail/media pages, and each manual
slot initializes once. Other page types have no biography ads. `/ads.txt` serves
the live site's original publisher authorization only for the Biog theme.

Analytics is in `templates/themes/biog/_analytics.html`. It preserves the PHP
theme's `UA-144678563-1` identifier for parity. **Universal Analytics is retired
and that ID will not collect new traffic.** Replace both occurrences with the
site's current GA4 measurement ID before expecting working analytics. See
[Google's retirement notice](https://support.google.com/analytics/answer/11583528?hl=en).

Content and template context cannot replace provider code. Restart/redeploy after
changing theme code; this clears HTML cached with the previous version.
Analytics remains in every Biog HTML page; biography ads use the placements above.
Provider requests happen only in the visitor's browser; the server does not
contact Google. Ad delivery
still depends on the publisher account and site being approved in AdSense.

The cache accepts supported analytics and publisher cookies automatically for
Biog. Public HTML does not vary by those cookies;
application/session cookies still bypass caching.
The names follow Google's [GA4 cookie reference](https://support.google.com/analytics/answer/11397207?hl=en)
and [publisher cookie reference](https://support.google.com/admanager/answer/15304323?hl=en).

## Bounded website caches and fresh API queries

Each deployment normally serves one site with one worker. Biog and ODSSF therefore
have independent budgets. The default **128 MiB retained-memory allocation** is
split into **32 MiB HTML** and **96 MiB content**. Accounting includes the owned
Python containers and cached payloads, not just response-body bytes. This limit
covers retained caches; active requests, database-driver buffers, temporary
catalog construction, deserialization, and Python allocator overhead still need
memory headroom. It is not a hard process-RAM limit.

```dotenv
CACHE_MEMORY_MAX_BYTES=134217728
PAGE_CACHE_MAX_BYTES=33554432
# Optional: defaults to CACHE_MEMORY_MAX_BYTES minus PAGE_CACHE_MAX_BYTES.
CONTENT_CACHE_MAX_BYTES=100663296
CONTENT_CACHE_DISK_MAX_BYTES=268435456
CONTENT_CACHE_TTL_SECONDS=300
CONTENT_CACHE_STALE_SECONDS=86400
CONTENT_CACHE_WARMUP=true
```

All byte settings must be positive integers. HTML plus content allocations must
fit the total. An existing explicit 64 MiB HTML setting leaves 64 MiB for content
when `CONTENT_CACHE_MAX_BYTES` is omitted. If it is explicitly set to 96 MiB,
reduce HTML to 32 MiB or deliberately increase the total before restarting.
Configuration errors identify setting names without echoing values. The code
retains tenant isolation and shares one content allocation if an application is
configured with multiple sites; it never multiplies the per-deployment budget.

Public website pages share a prepared catalog. Startup warms it before readiness;
set warmup to false to load it lazily. A public read after five minutes can serve
the existing catalog while one background worker refreshes it. Failed refreshes
back off for 30 seconds without extending the original one-day stale window.
Website catalog construction reads source rows in small batches instead of
loading seven complete source tables at once. Full catalog builds are serialized
per application; targeted API reads do not wait for those background builds.
PostgreSQL read operations use a read-only repeatable-read transaction so batched
results share one database snapshot. Externally supplied connections retain their
caller-owned transaction/isolation. Shutdown drains background work before disposing database pools.

A catalog that does not fit its memory allocation is kept in a private temporary
disk snapshot, bounded by the shared disk allocation. Disk hits avoid another
full database read, but deserialize the catalog and can be slower than memory
hits. Concurrent readers can share the decoded result while they use it; the
cache does not strongly retain that decoded graph afterward. Spill files are
removed on invalidation, replacement, and shutdown. Temporary replacement files
and decoded working sets can temporarily exceed the retained allocations.
If neither memory nor disk can admit a snapshot, the current request can still
use it uncached. Rejections are counted; subsequent cold requests can
require another serialized database read. No cache-hit guarantee is made for
datasets that exceed both allocations. Corrupt spill files are discarded and
rebuilt. Set the content TTL to zero to disable shared catalog caching.

**Content API calls query the current database and return results without
building or populating website caches.** Individual content reads project the
requested record and its related-card dependencies. Lists and link searches
process relational records in bounded batches where legacy field conversion is
needed. Authentication, publication checks, response shapes, and ETags are
preserved. The editorial endpoint always reads fresh data; its legacy `fresh`
parameter is still accepted for compatibility. Writes return their database
result and invalidate affected website entries; they do not rebuild a cache.
Optimistic edit checks re-read the target after acquiring its database row lock.

Public website pages reuse their shared catalog even when browser cookies or
reload headers bypass rendered HTML. Native Laravel/SQL changes become visible
in the catalog after refresh; rendered HTML has its own lifetime below.

### Rendered HTML

Complete successful public HTML responses are kept for **24 hours**, up to
**2,048 entries** within the 32 MiB allocation. Each response payload may be up to
2 MiB. Least recently used entries are evicted when memory or entry limits are
reached, with expired entries removed first. Reads promote hot entries; oversized
responses are served without being stored or evicting useful cached pages.

Keys include tenant, scheme, exact domain/port, theme/version, path, and complete
query string. Host validation runs before lookup. Successful content writes
invalidate the affected detail/media pages, related cards, and matching listings;
unrelated pages remain available. Generation checks prevent older in-flight
renders from restoring invalidated content. Failed writes preserve valid pages.

During the final hour of a default lifetime, a hit serves the response first,
then starts a background HTML refresh using the shared public catalog. Only one
background HTML refresh runs at a time. The previous page can be served for up
to five minutes after its original expiry. Success replaces the entry; errors do
not extend its grace period. Requests for the same missing page share one build.

Only anonymous public HTML GET responses are cached. API/health/docs, static
assets, errors, redirects, non-GET requests, credentials/application cookies,
explicit bypass requests, and responses with Set-Cookie, Vary, private/no-store,
or no-cache directives are excluded. Supported Cloudflare, analytics, and
publisher-only cookies do not personalize pages and retain their existing bypass
rules. Responses report `X-Page-Cache: HIT`, `MISS`, or `BYPASS`.

```dotenv
PAGE_CACHE_TTL_SECONDS=86400
PAGE_CACHE_MAX_ENTRIES=2048
PAGE_CACHE_MAX_PAGE_BYTES=2097152
PAGE_CACHE_REFRESH_AHEAD_SECONDS=3600
PAGE_CACHE_STALE_SECONDS=300
```

TTL may be zero to disable HTML caching. Refresh-ahead is capped at TTL; it
defaults to 10% of TTL or one hour, whichever is smaller. Stale grace may be zero.
Restart after changing settings. Caches are process-local: retain one worker for
immediate write invalidation and one budget per deployment.

### Diagnostics and invalidation

`app.state.page_cache.stats()` reports lookup hits/misses, LRU evictions,
oversized rejections, current accounted bytes, and entries. These are cache
operations, not unique HTTP-request counts: coalesced waiting requests may retry
lookup. Each repository's public cache `stats()` separates memory hits and disk
hits, cold misses, background refreshes, disk spills, admission rejections, and
retained memory/disk bytes. `app.state.cache_resources.stats()` gives shared
content and disk totals. These internal counters expose no content or secrets;
no new public diagnostics endpoint is installed.

If application code changes content directly through a repository, call
`app.state.page_cache.invalidate_content(tenant_id, before, after)` after a
successful write (`None` for before when creating, or after when deleting).
`invalidate_tenant(tenant_id)` clears one site's HTML; `clear()` clears all HTML.
Repository writes already invalidate shared content snapshots.

## Catalog and biography pages

`/biography` lists six biographies per page with alphabetical sorting. The homepage
previews up to nine records and links to the full index. `/categories` derives its
directory and counts from the stored content; `/category/{slug}` shows that field's
biographies. Familiar category names use short URLs such as `/category/music`.
Unusual punctuation, casing, or Unicode labels include their encoded identity to
keep URLs unique without a separate category table.

Search accepts `q`, an optional exact `category` label, `sort=name` or `name_desc`,
and a positive `page` number. Category and index pages accept `sort` and `page`.
All whitespace-separated search words must occur in the biography's own name,
category, subtitle, summary, role, introduction, facts, or section text, ignoring
case. Related-card snapshots are excluded. Search punctuation is literal, including
SQL wildcard characters. A blank unfiltered search shows an introductory prompt.
Filters and pagination preserve the current query and sort; changing a filter or
sort starts at page one. Unknown categories and pages past the last result return
an HTML 404. Existing homepage query links redirect to `/search`.

The repository builds catalog cards from published content and approved versions. Category counts are independent of the active search.

`/tags` lists topics and counts, while `/tag/{slug}` lists matching biographies.
Linked quick facts open `/bio/{key}/{value}` collections. These new discovery flows
use the selected relational repository (or the isolated mock collection in mock mode). Both reuse the existing card layout, sorting, and
pagination. Fact value URLs retain their exact display identity to avoid collisions.

Each profile has Biography, Images, Videos, and Timeline navigation. The media pages read
the selected document, display empty states when needed, and link back to its story.
`/video/{youtube_id}` opens an on-site watch page; the YouTube iframe loads only after
the reader presses Play, with a direct YouTube fallback. The example video is
[Elon Musk's TED2017 conversation](https://www.ted.com/talks/elon_musk_the_future_we_re_building_and_boring).
No external video or social SDK loads on ordinary biography pages.

The footer links About, Contact, Terms of Use, and Privacy Policy. Policy pages at
`/static/terms-of-use` and `/static/privacy-policy` are labeled previews awaiting
final publisher copy. The contact form validates fields and opens a local message
preview; it does not send or persist messages. Correction links prefill its `subject`
query parameter. `/category` and `/search/results` redirect to the current public
pages, preserving search query parameters. No admin or account pages were added.

Homepage cards open `/biography/{slug}`. Each profile shows its introduction, quick
facts, numbered sections, source links, stored reading time, and embedded related
profiles. Unknown slugs return an HTML 404 with a link back to the collection.
Header, footer, and profile cards are shared Jinja templates.

Facts contain either one `value` or a list of `values` for attributes such as education
and occupations. Jinja escapes all displayed text; paragraphs are not treated as HTML.
The short sample biographies cite public sources.

## Styling

The compiled stylesheet is included in `src/pythoncontent/static/site.css`, so
running the app does not require Node.js or an external CSS CDN. To change styles,
install the frontend build dependencies and compile Tailwind:

```sh
npm ci --prefix frontend
npm run build --prefix frontend
```

For live CSS compilation, use `npm run watch --prefix frontend` in another terminal.
Edit `frontend/styles.css` for the theme and
`src/pythoncontent/templates/` for the page views. The frontend dependency
overrides keep the watcher on its compatible 2.6 release, which replaces the
older glob dependency chain.

## Checks

```sh
python -m pip install -e '.[dev]'
python -m pytest tests/python -q
```

The checks cover homepage rendering, local CSS, combined filtering, pagination,
category counts and unique URLs, query/sort preservation, empty states, safe search
output, biography navigation and rendering for all seven profiles, related profiles,
HTML 404s, safe document text, and the mock health endpoint. Storage checks validate the payload contract, relational reads and writes,
transactional imports, explicit schema initialization, and table-prefix isolation.
Public frontend checks also cover topics, exact fact-value collections, media views,
safe video IDs, preview policies, asset routing, escaped contact subject prefill,
and local-only contact form semantics.
Editing checks cover key authentication, whole-document and collection/item edits,
immutable identity, validation without partial writes, ETags, concurrent mock writes,
and conditional PostgreSQL writes using isolated sessions and compiled statements.
Multitenancy checks cover host validation, aliases, independent API keys, tenant
isolation across public pages and editing, duplicate slugs in different tenants,
shared mock views/locking, and separate PostgreSQL database selection.
Cache checks cover exact response reuse without repository queries, domain/query
separation, successful-write invalidation, failed-write retention, expiry, memory
limits/eviction, streaming capture, cache bypass, and stale-render prevention.

References: [FastAPI](https://fastapi.tiangolo.com/tutorial/first-steps/) and
[SQLAlchemy](https://docs.sqlalchemy.org/en/20/).
