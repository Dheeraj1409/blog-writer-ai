"""The research agent's tools for one post: search the web, read a page, ask what a search box
suggests. Searches and pages are saved as the post's evidence (the searches and pages tables),
within the post's budgets; suggestions are saved as steps.

- Once per post. A search or a page done before returns what was saved, so a stage that runs
  again after a crash or a retry fetches nothing new. A page that failed stays failed: there
  are other results to read.
- The budgets (MAX_SEARCHES, MAX_PAGES) count saved rows, so a crash doesn't reset them. Past
  one: BudgetSpent, and the agent writes the brief with what it has.
- Only pages that a search for this post found can be read. A page can't send the agent
  anywhere else (a link in an injected instruction, an address to leak the prompt to), and
  every source in a brief is one a search found.
- Saving checks the lease, as steps do: a worker that lost the post saves nothing.
"""

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass

import httpx2 as httpx
from psycopg.types.json import Jsonb

from blogwriter import search, sources, web
from blogwriter.jobs import LeaseLost, StageContext
from blogwriter.search import Hit


class BudgetSpent(Exception):
    """The post's searches, or its pages, are used up."""


@dataclass(frozen=True, slots=True)
class Source:
    """A page as saved for the post; page_id None: refused, not saved."""

    page_id: int | None
    page: web.Page


# In web.Page's field order.
_PAGE = (
    "url, status, source, tier, reason, final_url, format, title, site, published, text,"
    " page_starts, flags, bytes, ms, headings"
)


class Tools:
    def __init__(self, ctx: StageContext, reader: web.Reader, client: httpx.AsyncClient) -> None:
        self.ctx = ctx
        self.reader = reader
        self.client = client  # the search provider's
        self._searching = asyncio.Lock()
        self._budget = asyncio.Lock()
        self._page_locks: dict[str, asyncio.Lock] = {}
        self._opening = 0  # pages being read now, not saved yet

    async def search(self, query: str, domains: Sequence[str] = ()) -> list[Hit]:
        """What the agent sees for QUERY (search.ranked); all the hits are saved. DOMAINS: only
        pages on these sites."""
        return search.ranked(await self.results(query, domains), self.ctx.settings.search_results)

    async def results(self, query: str, domains: Sequence[str] = ()) -> list[Hit]:
        """Every hit for QUERY in the provider's order, not-sources included: what ranks. A
        search is saved under its query with the site filter, as a provider would show it."""
        query = " ".join(query.lower().split())
        if not query:
            raise ValueError("an empty query")
        key = search.with_sites(query, domains)
        s, post = self.ctx.settings, self.ctx.post
        async with self._searching:
            cur = await self.ctx.conn.execute(
                "SELECT hits FROM searches WHERE post_id = %s AND query = %s",
                (post.post_id, key),
            )
            if (row := await cur.fetchone()) is not None:
                return [Hit(**h) for h in row[0]]
            if (used := await self._count("searches")) >= s.max_searches:
                raise BudgetSpent(f"all {used} searches are used")
            start = time.perf_counter()
            hits = await search.search(self.client, s, query, domains)
            ms = round((time.perf_counter() - start) * 1000)
            await self._insert(
                "INSERT INTO searches (post_id, query, provider, hits, ms)"
                " SELECT post_id, %s::text, %s::text, %s, %s::integer FROM posts"
                " WHERE post_id = %s AND lease_token = %s FOR SHARE RETURNING post_id",
                (key, s.search_provider, Jsonb([h.to_json() for h in hits]), ms),
            )
        return hits

    async def suggest(self, query: str) -> list[str]:
        """What a search box suggests for QUERY, asked once per post (a step). Cheap and
        bounded by the caller, so it has no budget of its own."""
        query = " ".join(query.lower().split())
        settings = self.ctx.settings
        return await self.ctx.step(
            f"suggest:{query}", lambda: search.suggest(self.client, settings, query)
        )

    async def read(self, url: str) -> Source:
        """URL's page, read once for the post. Never raises for the page's sake (a page that
        can't be read comes back skipped or failed, with the reason); BudgetSpent past
        MAX_PAGES, where skipped pages don't count."""
        try:
            url = sources.normalize(url)
        except ValueError as e:
            return Source(None, web.Page(url, "skipped", "other", None, reason=str(e)))
        # The same page asked for twice at once is read once; the second gets the saved one.
        async with self._page_locks.setdefault(url, asyncio.Lock()):
            if (saved := await self._saved(url)) is not None:
                return saved
            kind = sources.classify(url)
            if not await self._found(url):
                reason = "not in this post's search results: only pages a search found are read"
                return Source(None, web.Page(url, "skipped", kind, sources.tier(kind), reason))
            if kind == "blocked":  # skipped without a request, so it needs no budget
                page = await self.reader.read(url)
                return Source(await self._save(page), page)
            async with self._budget:
                used = await self._count("pages", "AND status <> 'skipped'") + self._opening
                if used >= self.ctx.settings.max_pages:
                    raise BudgetSpent(f"all {used} pages are used")
                self._opening += 1
            try:
                page = await self.reader.read(url)
                return Source(await self._save(page), page)
            finally:
                self._opening -= 1

    async def pages(self) -> list[Source]:
        """The pages read for the post, the most trusted first."""
        cur = await self.ctx.conn.execute(
            f"SELECT page_id, {_PAGE} FROM pages WHERE post_id = %s AND status = 'read'"
            " ORDER BY tier, page_id",
            (self.ctx.post.post_id,),
        )
        return [_source(row) for row in await cur.fetchall()]

    async def left(self) -> tuple[int, int]:
        """Searches and pages the post has left."""
        s = self.ctx.settings
        searches = await self._count("searches")
        pages = await self._count("pages", "AND status <> 'skipped'")
        return s.max_searches - searches, s.max_pages - pages - self._opening

    async def _count(self, table: str, where: str = "") -> int:
        cur = await self.ctx.conn.execute(
            f"SELECT count(*) FROM {table} WHERE post_id = %s {where}", (self.ctx.post.post_id,)
        )
        (n,) = await cur.fetchone()  # type: ignore[misc]
        return n

    async def _found(self, url: str) -> bool:
        cur = await self.ctx.conn.execute(
            "SELECT EXISTS (SELECT 1 FROM searches s, jsonb_array_elements(s.hits) h"
            " WHERE s.post_id = %s AND h->>'url' = %s)",
            (self.ctx.post.post_id, url),
        )
        (found,) = await cur.fetchone()  # type: ignore[misc]
        return found

    async def _saved(self, url: str) -> Source | None:
        cur = await self.ctx.conn.execute(
            f"SELECT page_id, {_PAGE} FROM pages WHERE post_id = %s AND url = %s",
            (self.ctx.post.post_id, url),
        )
        row = await cur.fetchone()
        return None if row is None else _source(row)

    async def _save(self, p: web.Page) -> int:
        return await self._insert(
            f"INSERT INTO pages (post_id, {_PAGE}, sha256) SELECT post_id, %s::text, %s::text,"
            " %s::text, %s::smallint, %s::text, %s::text, %s::text, %s::text, %s::text,"
            " %s::date, %s::text, %s::integer[], %s::text[], %s::integer, %s::integer,"
            " %s::text[], %s::text"
            " FROM posts WHERE post_id = %s AND lease_token = %s FOR SHARE RETURNING page_id",
            (
                p.url,
                p.status,
                p.source,
                p.tier,
                p.reason,
                p.final_url,
                p.format,
                p.title,
                p.site,
                p.published,
                p.text,
                list(p.page_starts),
                list(p.flags),
                p.bytes,
                p.ms,
                list(p.headings),
                web.digest(p.text) if p.text is not None else None,
            ),
        )

    async def _insert(self, sql: str, params: tuple) -> int:
        """One statement that saves only while this worker holds the post's lease. FOR SHARE: a
        takeover under way is waited for, and its new token then fails the check."""
        post = self.ctx.post
        cur = await self.ctx.conn.execute(sql, (*params, post.post_id, post.lease_token))
        if (row := await cur.fetchone()) is None:
            raise LeaseLost(post.post_id)
        return row[0]


def _source(row: tuple) -> Source:
    page_id, *fields = row
    for i in (11, 12, 15):  # page_starts, flags, headings: arrays come back as lists
        fields[i] = tuple(fields[i])
    return Source(page_id, web.Page(*fields))
