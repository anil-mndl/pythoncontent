# Wikidata biography quick facts

Use this lookup to gather structured fact candidates for an existing biography.
It ports Avocado's property mappings without its MongoDB writer. The lookup is
read-only; the agent decides which facts are supported and saves any biography
changes separately through the existing editing API.

## Request

Use the selected site's own origin and credential, following
[editorial-refresh.md](editorial-refresh.md). A key with `content:read` can fetch
Wikidata facts; applying them to a biography also requires `content:update`.

```http
GET /api/wikidata/Q42
Authorization: Bearer <selected-site-key>
```

Replace Q42 with the subject's actual Wikidata item ID. Q/q plus a nonzero
numeric ID is accepted and normalized to uppercase. Do not pass a Wikipedia URL,
search phrase or an arbitrary URL. No Wikidata API key is required, and the
server never forwards the site's content API key to Wikimedia.

The response contains:

| Field | Meaning |
| --- | --- |
| `qid`, `requested_qid` | Resolved item ID and normalized requested ID; check for redirects. |
| `name`, `description` | Identity information to check against the biography. |
| `source_url`, `fetched_at` | Wikidata item URL and retrieval timestamp. |
| `values` | Plain key/value dictionary; multiple distinct values remain separate. |
| `facts` | Candidate entries matching the biography API's Fact schema. |
| `statements` | Property IDs, ranks, entity IDs, dates/units, qualifiers and references for interpreting the values. |
| `warnings`, `complete` | Missing labels, unsupported data or bounded/truncated processing that needs review. |

Illustrative excerpt, not a complete live response or a complete occupation list:

```json
{
  "qid": "Q42",
  "name": "Douglas Adams",
  "values": {
    "birth_date": "1952-03-11",
    "occupations": ["writer", "screenwriter"]
  },
  "facts": [
    {"key": "birth_date", "label": "Birth date", "value": "1952-03-11"},
    {"key": "occupations", "label": "Occupations", "values": ["writer", "screenwriter"]}
  ]
}
```

## What is extracted

The mappings cover Avocado's birth name/date, occupations, gender, parents,
spouse, number of children, siblings/relatives, awards, positions, citizenship,
birthplace, languages, employers, pseudonyms, appearance/measurements, education,
degrees, religion, ethnic group, notable works, owned entities, genre, work-period
dates, medical conditions, voice type, instruments and external/social IDs.
Date of death is included as well.

Keys follow Avocado's normalized output, including `birth_date`, `fathers_name`,
`mothers_name` and `eye_color`. Name/description are metadata rather than repeated
quick-fact cards. `children` is the **number of children**, not their names;
zero is meaningful. `image` is a Commons filename, not an uploaded S3 image or
an instruction to change the existing cover.

Occupations and other multiple values remain separate, including multiword
labels such as `television actor`. Dates retain supplied precision: a year-only
date must not become January 1. Quantities retain their actual units; height is
not assumed to be inches. Raw precision/calendar and quantity context remain in
`statements`. Unknown, unsupported and conflicting values require interpretation.
Preferred statements take precedence over normal statements; deprecated
statements are omitted.

## Review before merging

1. Confirm the Q-ID is the same subject, using name, description and contextual
   facts. A matching name alone is insufficient. Do not automatically attach an
   item selected by a search result or an unrelated person with the same name.
2. Read `warnings` and `statements`, even when `facts` is directly usable JSON.
   Multiple values can represent historical states or disagreement. Check
   relationship, employment, residence and position start/end qualifiers. An
   absent end date does not establish a current relationship or job.
3. Use Wikidata references as research leads. Open relevant supporting sources
   and corroborate important or sensitive claims, especially family, religion,
   ethnicity and medical conditions. Do not turn a Wikidata assertion into an
   independently verified fact merely because the lookup succeeded.
4. Preserve date precision and calendar meaning; do not fabricate exact dates,
   conversions or units. The API does not calculate age. If an age is needed,
   calculate only from sufficiently precise, verified dates, using the death
   date for a deceased subject, and date any current-age statement.
5. Select only useful supported quick facts. Keep existing verified facts that
   are absent from Wikidata. Missing/unknown values, partial results and empty
   arrays are not instructions to erase existing content. Do not blindly
   replace a previously verified fact with a different Wikidata value.
6. Merge by the existing fact key and its meaning; preserve unrelated entries
   and avoid duplicate labels. A birth name is not necessarily the current
   legal name. Preserve separate occupation values and temporal context.

## Save through the existing biography API

Read the current biography with `Accept-Encoding: identity` and keep its strong,
quoted ETag. Build the **complete merged facts array**; PATCH replaces arrays
in full. Validate the complete proposed document against `/api/agent/schema`.

```http
PATCH /api/content/biography/{slug}
Authorization: Bearer <selected-site-key>
Content-Type: application/json
If-Match: "<exact-current-strong-etag>"
```

The body is `{"facts": [all existing retained facts and selected new facts]}`;
that sentence is a description, not literal JSON to submit. Send actual Fact
objects using either `value` or `values`, never both. If the body, timeline or
summary needs a corresponding correction, include the complete intended changed
fields and follow the editorial workflow's evidence, keyword-research, date,
link-offset and fresh-eligibility checks.

On 412, re-read and reconcile without overwriting another editor's work. Keep
provenance in the private claim ledger and final report; do not append a public
"Sources & further reading" section or populate its `sources` list. Preserve
valid contextual inline citations. Verify the saved API document and public
quick-facts display after a successful write. Calling the lookup alone must
never change a biography.

## Failures and limits

422 means an invalid Q-ID; 404 means no available Wikidata item; 502 means an
invalid upstream response; 503 means temporarily unavailable/rate-limited; 504
means timeout. Do not interpret errors as an empty factual record. Follow the
editorial workflow's bounded read retries and respect longer retry instructions.
The server batches linked-label lookups and bounds response sizes, statement
counts and time. Review partial-result warnings rather than treating truncated
lists as complete. The endpoint must be deployed before a remote agent can use
it; these instructions do not deploy it or authorize an independent live edit.
