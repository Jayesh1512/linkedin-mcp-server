# REST API wrapper (scripts/rest_wrapper.py)

`scripts/rest_wrapper.py` is a thin REST proxy in front of a running LinkedIn
MCP server. It translates plain JSON HTTP calls into MCP JSON-RPC/SSE calls,
for clients that want to call these tools over HTTP without speaking the MCP
session/SSE protocol directly.

It is a separate process from the MCP server, not a replacement for it. Both
must be running; the wrapper opens an MCP client session to the server on
startup and proxies through it.

## Starting both processes

```bash
# 1. MCP server (must be running first)
uv run -m linkedin_mcp_server --transport streamable-http --host 127.0.0.1 --port 8000 &

# 2. REST wrapper (connects to the MCP server above)
uv run python scripts/rest_wrapper.py --port 8080 &
```

Wait a couple seconds after step 1 before starting step 2 — the wrapper fails
fast on startup if it can't reach the MCP server.

```bash
curl -s http://127.0.0.1:8080/health
```

## Endpoints

Currently wraps two of the twenty MCP tools:

### `GET /companies/{name}/posts`

Calls `get_company_posts`, then parses the raw innerText feed dump into a
post list. `{name}` is the company's LinkedIn URL slug (the path segment
after `/company/`, not always the display name).

```bash
curl -s "http://127.0.0.1:8080/companies/docker/posts" | jq '.posts[0]'
```

```json
{
  "posted": "6 hours ago",
  "content": "...",
  "link": "https://lnkd.in/...",
  "hashtags": ["docks", "drones"],
  "likes": 11,
  "comments": 0,
  "reposts": 2
}
```

Known limitation: posts backed by a live-event card instead of a normal
text/image post don't have the usual `Follow\n...\n…more` shape, so `content`
falls back to UI chrome for those entries. Cosmetic, not fixed.

### `GET /companies/{name}/employees`

Without `?keywords=`: calls `get_company_employees` once with no filter to
read the `what_they_do` demographics breakdown (top 5 functions LinkedIn
exposes, e.g. Engineering, Sales, Marketing), then calls it again once per
function, using each function name as the `keywords` filter. All resulting
employee lists are merged and deduplicated (by profile URL when known,
otherwise by name+title). Six live page loads for the default sweep, so this
is noticeably slower than `/posts` — budget ~30s.

```bash
curl -s "http://127.0.0.1:8080/companies/flytbase/employees" | jq
```

```json
{
  "employees": [
    {
      "name": "Kanchi Baldwa",
      "title": "Founder's Office @FlytBase | NestGen '26 Coordinator-in-chief",
      "profile_url": "/in/kanchi-baldwa-474039167/"
    },
    {
      "name": null,
      "title": "Robotics Enthusiast",
      "profile_url": null
    }
  ]
}
```

Most LinkedIn employee cards only reveal a headline, not a name (shown as
"LinkedIn Member" with a blurred photo) — those come back with `name: null`
and `profile_url: null`. Only the minority of cards LinkedIn reveals a real
name for carry a `profile_url`.

Pass `?keywords=<term>` to skip the category sweep and run a single filtered
call instead (old narrow behavior):

```bash
curl -s "http://127.0.0.1:8080/companies/flytbase/employees?keywords=engineer" | jq
```

### `GET /health`

Liveness check, `{"status": "ok"}`.

## Parser self-check

The `posts`/`employees` text parsers are regex-based (LinkedIn's innerText
has no stable per-item container). Run the self-check against canned sample
text after changing the parsing logic:

```bash
uv run python scripts/rest_wrapper.py --selftest
```

## Known limitations

- Both parsers key off English-locale text (`"Feed post number N"`, `"Where
  they live"`, `"...ago"`, `"degree connection"`). If the scraping account's
  LinkedIn locale isn't English, or LinkedIn changes this copy, the parsers
  degrade to empty/partial results rather than raising — check
  `sections.posts` / `sections.employees` in the raw MCP tool response
  directly when that happens.
- Only two of the twenty MCP tools are wrapped. Adding another follows the
  same one-function-per-route pattern already in the file.
