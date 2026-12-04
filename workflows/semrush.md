# SEMrush keyword research instructions

Read this file before making SEMrush requests for any content workflow. Use
SEMrush to understand search intent and useful topics; verify article facts
independently through reliable sources.

## Credentials

The saved credentials are in:

`/Users/elixir/Developer/api keys/semrush.env`

Load this file privately with an environment parser and use **`SEMRUSH_KEY_V3`**
for the Version 3 SEO API. The file also contains
`SEMRUSH_KEY_DOESNT_WORK` and `SEMRUSH_KEY_FULL_PERMISSION_DOESNT_WORK`; these are
marked nonworking and must not be used as fallback keys. A populated value is
not proof of current API access or available units; check the actual response.

Do not copy the key into the repository, article, citations, reports, terminal
output or browser address bar. Keep it separate from the Biog/ODSSF content API
keys. Use HTTPS and send it only to the official SEMrush API endpoint. Version 3
requests can require a `key` query parameter: supply that privately in the HTTP
client and redact URLs, errors and logs before displaying or saving them. Never
forward the key to another host through a redirect.

Consult the official [Version 3 quick start](https://developer.semrush.com/api/v3/get-started/quick-start/)
and [SEO API overview](https://developer.semrush.com/api/v3/seo/overview/) for the
current report names, parameters, fields, authentication and unit costs. Do not
guess an endpoint or substitute Version 4 authentication for the saved V3 key.

## Mandatory rate limit: at most one request per second

**Never make more than one SEMrush API call per second.** This is the project's
limit, regardless of any higher allowance on the SEMrush account.

- Send requests sequentially, with only one request in flight.
- Wait **at least one full second after a request completes** before starting
  the next request. Apply this to every attempt, including balance checks,
  pagination, retries and failed requests. This deliberately keeps the rate
  below the one-request-per-second ceiling.
- Share the limit across Biog, ODSSF, workers, agents and processes using the
  same key. Use a shared request gate or serialize SEMrush work; separate
  per-agent timers do not enforce the shared limit. If a shared gate is not
  available, only one coordinated SEMrush job may use the key at a time.
- Do not issue parallel requests, use concurrent batches or burst requests at
  second boundaries. Queue each request and wait for its turn.
- On rate limiting, honor a longer `Retry-After` interval. For transient errors,
  allow at most three total attempts: the initial request and up to two retries,
  waiting at least 2 seconds before the first retry and 4 before the second.
  Every retry still passes through the same gate.
  Stop on invalid credentials, denied permissions or exhausted API units.

Check the available units before research. Use bounded reports, small row limits
and cached results for repeated identical queries within the same run. Rate
limiting does not limit billable units: a single report can charge per row.
Do not buy units, change subscriptions or create keys as part of this workflow.
Inspect both HTTP status and the response body for API errors; an error message
returned with HTTP 200 is not keyword data or evidence of zero search volume.

## Research for an article or biography

1. Confirm the subject's identity and the target country/database and language.
   For Biog/ODSSF, use the US database and English by default unless the run
   specifies another audience. Record these choices and the research date.
2. Start with the person's professional name and verified full-name variations,
   or the article's central topic. Query the available keyword overview and
   related/question reports supported by the account. Limit discovery results
   initially to about 20 rows per report and expand only when useful.
3. Compare relevant phrases, long-tail questions and topic variations. Retain
   returned search volume, keyword difficulty and intent when available. Mark
   missing fields as unknown; never invent metrics or treat missing data as zero.
   If a metric needs a separate report, that request also follows the rate limit.
4. Choose one primary phrase and a small set of supporting terms that match the
   actual subject and reader needs. Distinguish namesakes. High volume alone
   does not justify irrelevant sections, unsupported relationship claims or
   speculative income/net-worth figures.
5. Use the findings to guide relevant questions, section headings, the SEO title,
   description and natural wording. Preserve accurate facts, the existing slug
   and useful detail. Avoid keyword stuffing and fixed keyword-density targets.
   Search metrics are estimates, not factual sources, site traffic counts or a
   guarantee of rankings.
6. Keep a concise research record: keyword, country/database, language, date,
   available metrics, search intent, chosen primary/supporting role and the
   reader question it helps answer. Store no keys or credential-bearing URLs.
   Include a short keyword-research summary in the workflow's final report.

If required keyword research cannot be completed because credentials, access,
units or the API are unavailable, return a factual-editing proposal with the
blocker and do not automatically publish that run. Do not silently skip the
step or claim that content was optimized using SEMrush without actual results.
