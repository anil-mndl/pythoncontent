# Agent workflows

These documents are reusable instructions for an agent with web research and HTTP
tools. They are not a scheduler or a background worker. Invoke a workflow with a
site; it loads that site's private credentials and uses the site's API.

| Workflow | Purpose | Invocation |
| --- | --- | --- |
| [Editorial refresh](editorial-refresh.md) | Find historically popular stale biographies/articles, fact-check them, improve reader value and publish verified substantive updates. | “Run `workflows/editorial-refresh.md` for `biog`.” |
| [Internal link building](internal-link-building.md) | Discover and validate contextual internal-link destinations while preserving existing links. | Use directly or as part of editorial refresh. |

Editorial refresh defaults to 180 days of staleness, at most 20 inspected
candidates, and one automatically published update per run. Use `site=odssf` for
ODSSF or `publish=false` for a researched proposal without writes. It requires the
deployed refresh queue API; implementing these files does not deploy that API or
modify live articles.
