"""Web search for the research agent: a query in, results out, each with its source tier.

Three providers behind one function (SEARCH_PROVIDER): SearXNG, self-hosted in
docker-compose.yml, needs no key and is what runs now; Brave and Tavily are hosted APIs, a key
each. SearXNG asks public engines (Google, DuckDuckGo) and merges what they return, so it breaks
when they rate-limit it; a hosted API is the dependable choice for production.

The search client talks only to the configured provider, so it isn't the page reader's guarded
client (web.py): SearXNG runs on localhost, which the reader refuses."""

import html
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass

import httpx2 as httpx

from blogwriter import sources, web
from blogwriter.config import Settings

# The first brand's readers are in India. Moves to the brand profile when a brand's aren't.
COUNTRY = "IN"


class SearchFailed(Exception):
    """The provider answered, but couldn't search (every engine behind SearXNG failed)."""


@dataclass(frozen=True, slots=True)
class Hit:
    url: str  # normalized
    title: str
    snippet: str
    source: sources.Kind
    tier: int | None  # None: not a source, not read
    rank: int  # the provider's order, from 1: what ranks for the query

    def to_json(self) -> dict:
        return asdict(self)


Raw = list[tuple[str, str, str]]  # (url, title, snippet) in the provider's order
Provider = Callable[[httpx.AsyncClient, Settings, str], Awaitable[Raw]]


def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0), trust_env=False)


async def search(client: httpx.AsyncClient, settings: Settings, query: str) -> list[Hit]:
    """All the provider's results for QUERY, in its order, without duplicates, titles and
    snippets cleaned like page text (they reach the model too)."""
    raw = await PROVIDERS[settings.search_provider](client, settings, query)
    hits: list[Hit] = []
    seen: set[str] = set()
    for url, title, snippet in raw:
        try:
            url = sources.normalize(url)
        except ValueError:
            continue
        if url in seen:
            continue
        seen.add(url)
        source = sources.classify(url)
        hits.append(
            Hit(
                url=url,
                title=web.clean(_text(title), []),
                snippet=web.clean(_text(snippet), []),
                source=source,
                tier=sources.tier(source),
                rank=len(hits) + 1,
            )
        )
    return hits


def ranked(hits: list[Hit], n: int) -> list[Hit]:
    """The N the research agent sees: sources only, the most trusted tier first, then the
    provider's order."""
    readable = [h for h in hits if h.tier is not None]
    return sorted(readable, key=lambda h: (h.tier, h.rank))[:n]


def _text(fragment: str) -> str:
    """Snippets come with <strong> tags and entities."""
    return html.unescape(re.sub(r"<[^>]+>", "", fragment))


def _key(settings: Settings) -> str:
    if settings.search_api_key is None:
        raise ValueError(f"set SEARCH_API_KEY for {settings.search_provider} in .env")
    return settings.search_api_key.get_secret_value()


async def _searxng(client: httpx.AsyncClient, settings: Settings, query: str) -> Raw:
    response = await client.get(
        f"{settings.searxng_url.rstrip('/')}/search",
        params={"q": query, "format": "json", "language": f"en-{COUNTRY}", "safesearch": 1},
    )
    response.raise_for_status()
    data = response.json()
    results = data.get("results", [])
    if not results and data.get("unresponsive_engines"):
        failed = ", ".join(f"{engine} ({why})" for engine, why in data["unresponsive_engines"])
        raise SearchFailed(f"every search engine failed: {failed}")
    return [(r["url"], r.get("title") or "", r.get("content") or "") for r in results]


async def _brave(client: httpx.AsyncClient, settings: Settings, query: str) -> Raw:
    response = await client.get(
        "https://api.search.brave.com/res/v1/web/search",
        params={"q": query, "count": 20, "country": COUNTRY, "search_lang": "en"},
        headers={"X-Subscription-Token": _key(settings), "Accept": "application/json"},
    )
    response.raise_for_status()
    results = response.json().get("web", {}).get("results", [])
    return [(r["url"], r.get("title") or "", r.get("description") or "") for r in results]


async def _tavily(client: httpx.AsyncClient, settings: Settings, query: str) -> Raw:
    # Its raw page content stays off: the reader opens each page itself, so every source is one
    # this system actually read.
    response = await client.post(
        "https://api.tavily.com/search",
        json={
            "query": query,
            "max_results": 20,
            "search_depth": "basic",
            "country": {"IN": "india"}[COUNTRY],  # Tavily names countries
        },
        headers={"Authorization": f"Bearer {_key(settings)}"},
    )
    response.raise_for_status()
    results = response.json().get("results", [])
    return [(r["url"], r.get("title") or "", r.get("content") or "") for r in results]


PROVIDERS: dict[str, Provider] = {"searxng": _searxng, "brave": _brave, "tavily": _tavily}
