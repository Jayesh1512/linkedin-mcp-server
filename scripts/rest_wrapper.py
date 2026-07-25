"""REST-to-MCP proxy in front of a running LinkedIn MCP server.

Translates plain JSON HTTP calls into MCP JSON-RPC/SSE calls against a
server already running with --transport streamable-http, so non-MCP HTTP
clients (curl, a browser, another service) don't need to speak the MCP
session/SSE protocol directly.

Currently wraps three tools:

    GET /companies/search?q=                  -> search_companies, parsed into a
                                                   name + LinkedIn URL list
    GET /companies/{name}/posts               -> get_company_posts, parsed into a post list
    GET /companies/{name}/employees?keywords=  -> get_company_employees, parsed into
                                                   demographics + an employee list

Usage:
    uv run python scripts/rest_wrapper.py --mcp-url http://127.0.0.1:8000/mcp
"""

from __future__ import annotations

import argparse
import re
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urljoin

import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import CallToolResult
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

_POST_SPLIT_RE = re.compile(r"Feed post number \d+\n")
_AGE_RE = re.compile(r"(\d+\s+\w+\s+ago)")
_HASHTAG_RE = re.compile(r"hashtag\n#(\w+)")
_URL_RE = re.compile(r"https?://\S+")
_CONTENT_END_RE = re.compile(
    r"\n(?:…more|Activate to view|Your document is loading|Previously live|\d+:\d+\n)"
)
_ENGAGEMENT_RE = re.compile(
    r"\n(\d+)\n(?:(\d+)\s+comments?\n)?(?:(\d+)\s+reposts?\n)?Like\nComment\nRepost\nSend"
)

_DEMOGRAPHIC_ITEM_RE = re.compile(r"(\d+)\s+([^\n]+)\ntoggle off")
_EMPLOYEE_CARD_RE = re.compile(
    r"^([^\n]+)\n([^\n]+)\n \n\d\w*\+?\s+degree connection\n·\s*\d\w*\n([^\n]+)\nConnect"
)


def _parse_posts(raw_text: str) -> list[dict[str, Any]]:
    """Best-effort structural parse of a company posts feed's innerText dump.

    LinkedIn's innerText has no stable per-post container, only the
    repeating "Feed post number N" accessibility label as a delimiter, so
    this is heuristic and English-locale-only (ponytail: regex-over-text
    parsing, re-scrape the raw "posts" section directly if LinkedIn's
    accessibility label text or layout drifts and this starts returning []).
    """
    blocks = _POST_SPLIT_RE.split(raw_text)[1:]
    posts = []
    for block in blocks:
        age_match = _AGE_RE.search(block)

        content = ""
        follow_idx = block.find("Follow\n")
        if follow_idx != -1:
            content = block[follow_idx + len("Follow\n") :]
            end_match = _CONTENT_END_RE.search(content)
            if end_match:
                content = content[: end_match.start()]
        content = content.strip()

        engagement_match = _ENGAGEMENT_RE.search(block)
        likes = int(engagement_match.group(1)) if engagement_match else None
        comments = (
            int(engagement_match.group(2))
            if engagement_match and engagement_match.group(2)
            else 0
        )
        reposts = (
            int(engagement_match.group(3))
            if engagement_match and engagement_match.group(3)
            else 0
        )

        urls = _URL_RE.findall(block)

        posts.append(
            {
                "posted": age_match.group(1) if age_match else None,
                "content": content,
                "link": urls[0] if urls else None,
                "hashtags": _HASHTAG_RE.findall(block),
                "likes": likes,
                "comments": comments,
                "reposts": reposts,
            }
        )
    return posts


def _parse_company_search(references: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """company-kind references -> deduped {name, url} list, url made absolute."""
    seen: set[str] = set()
    companies = []
    for ref in references:
        url = ref.get("url")
        if ref.get("kind") != "company" or not url or url in seen:
            continue
        seen.add(url)
        companies.append(
            {"name": ref.get("text"), "url": urljoin("https://www.linkedin.com", url)}
        )
    return companies


def _extract_counted_list(text: str, start: str, end: str) -> list[dict[str, Any]]:
    start_idx = text.find(start)
    if start_idx == -1:
        return []
    start_idx += len(start)
    end_idx = text.find(end, start_idx)
    if end_idx == -1:
        end_idx = len(text)
    chunk = text[start_idx:end_idx]
    return [
        {"label": label.strip(), "count": int(count)}
        for count, label in _DEMOGRAPHIC_ITEM_RE.findall(chunk)
    ]


def _parse_employees(
    raw_text: str, references: list[dict[str, Any]]
) -> dict[str, Any]:
    """Best-effort structural parse of a company employees page's innerText dump.

    "Where they live"/"Where they studied"/"What they do" are stable
    English-locale section headers LinkedIn renders on this page (ponytail:
    text-keyed, re-scrape raw sections["employees"] directly if these
    headers drift or the account's locale isn't English).

    Employee cards mostly show only a blurred-photo placeholder ("LinkedIn
    Member") plus a headline; a minority reveal an actual name, which the
    scraper already captures cleanly as a person reference (kind=="person",
    url = profile path). We prefer that structured reference for the name
    and profile URL, and only fall back to regex on the surrounding text to
    recover the fuller headline attached to a revealed card.
    """
    demographics = {
        "where_they_live": _extract_counted_list(
            raw_text, "Where they live", "Where they studied"
        ),
        "where_they_studied": _extract_counted_list(
            raw_text, "Where they studied", "What they do"
        ),
        "what_they_do": _extract_counted_list(
            raw_text, "What they do", "People you may know"
        ),
    }

    name_to_url = {
        ref["text"]: ref["url"]
        for ref in references
        if ref.get("kind") == "person" and ref.get("text")
    }

    employees: list[dict[str, Any]] = []
    people_idx = raw_text.find("People you may know")
    if people_idx != -1:
        cards_text = raw_text[people_idx + len("People you may know") :]
        for block in re.split(r"\nLinkedIn Member\n", cards_text)[1:]:
            match = _EMPLOYEE_CARD_RE.match(block.strip())
            if match:
                _headline, name, headline2 = match.groups()
                employees.append(
                    {
                        "name": name,
                        "title": headline2,
                        "profile_url": name_to_url.get(name),
                    }
                )
            else:
                title = block.strip().split("\n", 1)[0]
                employees.append({"name": None, "title": title, "profile_url": None})

    return {"demographics": demographics, "employees": employees}


def _tool_result_to_response(result: CallToolResult) -> JSONResponse:
    text = "\n".join(getattr(block, "text", "") for block in result.content)
    if result.isError:
        return JSONResponse({"error": text or "tool call failed"}, status_code=400)
    if result.structuredContent is not None:
        return JSONResponse(result.structuredContent)
    return JSONResponse({"result": text})


async def _call_tool(
    session: ClientSession, tool_name: str, arguments: dict[str, Any]
) -> CallToolResult | JSONResponse:
    """Returns the raw CallToolResult, or a JSONResponse error on transport failure."""
    try:
        return await session.call_tool(tool_name, arguments)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)


async def _company_search(request: Request) -> JSONResponse:
    session: ClientSession = request.app.state.mcp_session
    query = request.query_params.get("q")
    if not query:
        return JSONResponse({"error": "missing required query param 'q'"}, status_code=400)

    result = await _call_tool(session, "search_companies", {"keywords": query})
    if isinstance(result, JSONResponse):
        return result
    if result.isError or result.structuredContent is None:
        return _tool_result_to_response(result)

    references = result.structuredContent.get("references", {}).get("search_results", [])
    return JSONResponse({"companies": _parse_company_search(references)})


async def _company_posts(request: Request) -> JSONResponse:
    session: ClientSession = request.app.state.mcp_session
    company_name = request.path_params["name"]
    result = await _call_tool(session, "get_company_posts", {"company_name": company_name})
    if isinstance(result, JSONResponse):
        return result
    if result.isError or result.structuredContent is None:
        return _tool_result_to_response(result)

    raw_posts = result.structuredContent.get("sections", {}).get("posts", "")
    return JSONResponse(
        {
            "url": result.structuredContent.get("url"),
            "posts": _parse_posts(raw_posts),
        }
    )


def _dedupe_employees(employees: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[Any] = set()
    deduped = []
    for employee in employees:
        key = employee["profile_url"] or (employee["name"], employee["title"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(employee)
    return deduped


async def _fetch_employees(
    session: ClientSession, company_name: str, keywords: str | None
) -> tuple[dict[str, Any], JSONResponse | None]:
    """Fetch + parse one get_company_employees call. Returns (parsed, error_response)."""
    arguments: dict[str, Any] = {"company_name": company_name}
    if keywords:
        arguments["keywords"] = keywords
    result = await _call_tool(session, "get_company_employees", arguments)
    if isinstance(result, JSONResponse):
        return {}, result
    if result.isError or result.structuredContent is None:
        return {}, _tool_result_to_response(result)

    raw = result.structuredContent.get("sections", {}).get("employees", "")
    references = result.structuredContent.get("references", {}).get("employees", [])
    return _parse_employees(raw, references), None


async def _company_employees(request: Request) -> JSONResponse:
    session: ClientSession = request.app.state.mcp_session
    company_name = request.path_params["name"]

    explicit_keywords = request.query_params.get("keywords")
    if explicit_keywords:
        parsed, error = await _fetch_employees(session, company_name, explicit_keywords)
        if error is not None:
            return error
        return JSONResponse({"employees": parsed["employees"]})

    base_parsed, error = await _fetch_employees(session, company_name, None)
    if error is not None:
        return error

    categories = [item["label"] for item in base_parsed["demographics"]["what_they_do"]]

    all_employees = list(base_parsed["employees"])
    for label in categories:
        category_parsed, error = await _fetch_employees(session, company_name, label)
        if error is not None:
            continue  # best-effort: one bad category shouldn't sink the rest
        all_employees.extend(category_parsed["employees"])

    return JSONResponse({"employees": _dedupe_employees(all_employees)})


async def _health(request: Request) -> JSONResponse:
    del request
    return JSONResponse({"status": "ok"})


def build_app(mcp_url: str) -> Starlette:
    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with streamablehttp_client(mcp_url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                app.state.mcp_session = session
                yield

    return Starlette(
        routes=[
            Route("/health", _health),
            Route("/companies/search", _company_search),
            Route("/companies/{name}/posts", _company_posts),
            Route("/companies/{name}/employees", _company_employees),
        ],
        lifespan=lifespan,
    )


def _selftest() -> None:
    sample = (
        "Feed post number 1\n"
        "Acme\nAcme\n10 followers\n10 followers\n"
        "2h • \n \n2 hours ago • Visible to anyone on or off LinkedIn\n"
        "Follow\n"
        "Hello world https://example.com/x\n"
        "hashtag\n#foo \nhashtag\n#bar\n"
        "…more\n"
        "5\n1 comment\n2 reposts\nLike\nComment\nRepost\nSend\n"
        "Feed post number 2\n"
        "Acme\nAcme\n10 followers\n10 followers\n"
        "1d • \n \n1 day ago • Visible to anyone on or off LinkedIn\n"
        "Follow\n"
        "No links or tags here\n"
        "…more\n"
        "3\nLike\nComment\nRepost\nSend\n"
    )
    posts = _parse_posts(sample)
    assert len(posts) == 2, posts
    assert posts[0]["posted"] == "2 hours ago", posts[0]
    assert posts[0]["link"] == "https://example.com/x", posts[0]
    assert posts[0]["hashtags"] == ["foo", "bar"], posts[0]
    assert posts[0]["likes"] == 5, posts[0]
    assert posts[0]["comments"] == 1, posts[0]
    assert posts[0]["reposts"] == 2, posts[0]
    assert "Hello world" in posts[0]["content"], posts[0]
    assert posts[1]["likes"] == 3 and posts[1]["comments"] == 0 and posts[1]["reposts"] == 0, posts[1]

    employees_sample = (
        "Where they live\n Add\n37 India\ntoggle off\n \n14 Pune Division\ntoggle off\n"
        "Where they studied\n Add\n3 Acme University\ntoggle off\n"
        "What they do\n30 Engineering\ntoggle off\n \n2 Sales\ntoggle off\n"
        "People you may know\n"
        "LinkedIn Member\n"
        "AI Engineer@Acme\n"
        "Jane Doe\n"
        " \n"
        "3rd+ degree connection\n"
        "· 3rd\n"
        "Artificial Intelligence Engineer at Acme\n"
        "Connect\n"
        "LinkedIn Member\n"
        "Robotics Enthusiast\n"
    )
    references = [{"kind": "person", "url": "/in/jane-doe-123/", "text": "Jane Doe"}]
    parsed = _parse_employees(employees_sample, references)
    assert parsed["demographics"]["where_they_live"] == [
        {"label": "India", "count": 37},
        {"label": "Pune Division", "count": 14},
    ], parsed
    assert parsed["demographics"]["what_they_do"] == [
        {"label": "Engineering", "count": 30},
        {"label": "Sales", "count": 2},
    ], parsed
    assert len(parsed["employees"]) == 2, parsed
    assert parsed["employees"][0] == {
        "name": "Jane Doe",
        "title": "Artificial Intelligence Engineer at Acme",
        "profile_url": "/in/jane-doe-123/",
    }, parsed
    assert parsed["employees"][1] == {
        "name": None,
        "title": "Robotics Enthusiast",
        "profile_url": None,
    }, parsed

    duplicated = parsed["employees"] + parsed["employees"]
    deduped = _dedupe_employees(duplicated)
    assert deduped == parsed["employees"], deduped

    search_refs = [
        {"kind": "company", "url": "/company/anthropicresearch/", "text": "Anthropic"},
        {"kind": "company", "url": "/company/anthropicresearch/", "text": "Anthropic"},
        {"kind": "person", "url": "/in/someone/", "text": "Someone"},
    ]
    companies = _parse_company_search(search_refs)
    assert companies == [
        {"name": "Anthropic", "url": "https://www.linkedin.com/company/anthropicresearch/"}
    ], companies

    print("selftest OK")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mcp-url",
        default="http://127.0.0.1:8000/mcp",
        help="Streamable-HTTP endpoint of a running LinkedIn MCP server",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Run the post-parser self-check against sample text and exit",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.selftest:
        _selftest()
        return
    uvicorn.run(build_app(args.mcp_url), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
