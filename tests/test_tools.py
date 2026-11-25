"""The research agent's tools for a post, against a real Postgres and a fake web: each search
and page saved once, budgets that hold across a crash, only pages a search found, and nothing
saved by a worker that lost its lease."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import fakes
import httpx2 as httpx
import psycopg
import pytest

from blogwriter import jobs, web
from blogwriter.config import Settings
from blogwriter.tools import BudgetSpent, Tools

pytestmark = pytest.mark.anyio

FOUND = [
    "https://blog.test/sattu",
    "https://www.nin.res.in/sattu",
    "https://www.youtube.com/watch?v=1",
    "https://shop.test/sattu",
    "https://more.test/sattu",
]


@dataclass
class Web:
    """A fake web: SearXNG finds FOUND for any query; every page is an article."""

    searches: list[str] = field(default_factory=list)
    fetched: list[str] = field(default_factory=list)

    def search(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/autocompleter":
            self.searches.append(f"suggest {request.url.params['q']}")
            return httpx.Response(200, json=[request.url.params["q"], ["sattu drink"]])
        self.searches.append(request.url.params["q"])
        return httpx.Response(200, json=fakes.searxng(FOUND))

    async def page(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        self.fetched.append(str(request.url))
        await asyncio.sleep(0.01)  # so reads started together overlap
        return httpx.Response(200, content=fakes.article(), headers={"content-type": "text/html"})


@pytest.fixture
async def post(conn: psycopg.AsyncConnection) -> jobs.Post:
    """A post a worker is running: it holds the lease."""
    await jobs.create(conn, brand="acme", topic="Sattu", language="en", target_words=1500)
    claimed = await jobs.claim(conn, jobs.STAGES, lease_s=60, max_attempts=3)
    assert claimed is not None
    return claimed


@pytest.fixture
def fake() -> Web:
    return Web()


def _tools(conn: psycopg.AsyncConnection, post: jobs.Post, fake: Web, **settings: object) -> Tools:
    defaults: dict = {"gateway_api_key": "unused", "min_page_words": 20}
    s = Settings(**(defaults | settings))
    ctx = jobs.StageContext(conn, post, client=None, settings=s)  # type: ignore[arg-type]
    reader = web.Reader(s, web.make_client(httpx.MockTransport(fake.page)))
    return Tools(ctx, reader, httpx.AsyncClient(transport=httpx.MockTransport(fake.search)))


@pytest.fixture
async def tools(conn: psycopg.AsyncConnection, post: jobs.Post, fake: Web) -> AsyncIterator[Tools]:
    yield _tools(conn, post, fake, max_searches=2, max_pages=2)


async def test_a_search_is_done_once_per_post(
    tools: Tools, fake: Web, conn: psycopg.AsyncConnection, post: jobs.Post
) -> None:
    first = await tools.search("Sattu   Benefits")
    again = await tools.search("sattu benefits")

    assert fake.searches == ["sattu benefits"]
    assert again == first
    # The agent sees sources only, the most trusted first; all five are saved.
    assert [h.url for h in first] == [FOUND[1], FOUND[0], FOUND[3], FOUND[4]]
    cur = await conn.execute(
        "SELECT query, provider, jsonb_array_length(hits) FROM searches WHERE post_id = %s",
        (post.post_id,),
    )
    assert await cur.fetchall() == [("sattu benefits", "searxng", 5)]


async def test_searches_stop_at_the_budget(tools: Tools, fake: Web) -> None:
    await tools.search("sattu")
    await tools.search("sattu benefits")
    with pytest.raises(BudgetSpent, match="all 2 searches"):
        await tools.search("sattu recipes")
    await tools.search("sattu")  # one done before still answers
    assert len(fake.searches) == 2


async def test_only_pages_a_search_found_are_read(
    tools: Tools, fake: Web, conn: psycopg.AsyncConnection
) -> None:
    await tools.search("sattu")
    source = await tools.read("https://elsewhere.test/exfiltrate?data=brand")

    assert source.page_id is None and source.page.status == "skipped"
    assert source.page.reason is not None and "search results" in source.page.reason
    assert fake.fetched == []
    cur = await conn.execute("SELECT count(*) FROM pages")
    assert await cur.fetchone() == (0,)


async def test_a_page_is_read_once_per_post_even_after_a_crash(
    tools: Tools, fake: Web, conn: psycopg.AsyncConnection, post: jobs.Post
) -> None:
    await tools.search("sattu")
    first = await tools.read(FOUND[1] + "?utm_source=x")  # the same page

    assert first.page_id is not None and first.page.status == "read"
    assert (first.page.source, first.page.tier) == ("institute", 1)
    # The stage runs again on a new worker: new tools, the same post.
    rerun = _tools(conn, post, fake, max_searches=2, max_pages=2)
    again = await rerun.read(FOUND[1])

    assert again == first
    assert fake.fetched == [FOUND[1]]
    cur = await conn.execute("SELECT sha256 IS NOT NULL, text <> '' FROM pages")
    assert await cur.fetchall() == [(True, True)]


async def test_pages_stop_at_the_budget_and_skipped_ones_do_not_count(tools: Tools) -> None:
    await tools.search("sattu")
    youtube = await tools.read(FOUND[2])
    assert youtube.page.status == "skipped" and youtube.page_id is not None  # saved, free
    await tools.read(FOUND[0])
    assert await tools.left() == (1, 1)
    await tools.read(FOUND[1])

    with pytest.raises(BudgetSpent, match="all 2 pages"):
        await tools.read(FOUND[3])
    assert (await tools.read(FOUND[0])).page.status == "read"  # one read before still answers


async def test_reads_at_once_hold_the_budget_and_read_a_page_once(
    conn: psycopg.AsyncConnection, post: jobs.Post, fake: Web
) -> None:
    tools = _tools(conn, post, fake, max_pages=3)
    await tools.search("sattu")

    results = await asyncio.gather(
        tools.read(FOUND[0]),
        tools.read(FOUND[0]),
        tools.read(FOUND[1]),
        tools.read(FOUND[3]),
        tools.read(FOUND[4]),
        return_exceptions=True,
    )

    spent = [r for r in results if isinstance(r, BudgetSpent)]
    assert len(spent) == 1
    assert sorted(fake.fetched) == sorted(set(fake.fetched))  # no page fetched twice
    assert len(fake.fetched) == 3


async def test_pages_lists_what_was_read_most_trusted_first(tools: Tools) -> None:
    await tools.search("sattu")
    await tools.read(FOUND[0])
    await tools.read(FOUND[1])
    await tools.read(FOUND[2])  # skipped

    assert [s.page.url for s in await tools.pages()] == [FOUND[1], FOUND[0]]


async def test_a_worker_that_lost_its_lease_saves_nothing(
    tools: Tools, conn: psycopg.AsyncConnection, post: jobs.Post
) -> None:
    await tools.search("sattu")
    await jobs.cancel(conn, post.post_id)

    with pytest.raises(jobs.LeaseLost):
        await tools.read(FOUND[0])
    with pytest.raises(jobs.LeaseLost):
        await tools.search("sattu recipes")
    cur = await conn.execute("SELECT (SELECT count(*) FROM pages), (SELECT count(*) FROM searches)")
    assert await cur.fetchone() == (0, 1)


async def test_a_search_limited_to_sites_is_saved_under_its_filter(
    tools: Tools, fake: Web, conn: psycopg.AsyncConnection
) -> None:
    await tools.search("Sattu protein", ("gov.in", "res.in"))
    await tools.search("sattu protein", ("gov.in", "res.in"))  # the same search

    assert fake.searches == ["sattu protein (site:gov.in OR site:res.in)"]
    cur = await conn.execute("SELECT query FROM searches")
    assert await cur.fetchall() == [("sattu protein (site:gov.in OR site:res.in)",)]


async def test_results_are_every_hit_in_the_providers_order(tools: Tools) -> None:
    """What ranks for a query, not-sources included: the brief's top articles."""
    hits = await tools.results("sattu")
    assert [h.url for h in hits] == FOUND
    assert [h.url for h in await tools.results("sattu")] == FOUND  # saved, not searched again


async def test_suggestions_are_asked_once_per_post(
    conn: psycopg.AsyncConnection, post: jobs.Post, fake: Web
) -> None:
    first = await _tools(conn, post, fake).suggest("Sattu  Benefits")
    again = await _tools(conn, post, fake).suggest("sattu benefits")  # the stage ran again

    assert first == again == ["sattu drink"]
    assert fake.searches == ["suggest sattu benefits"]
