"""The content brief (F2): what the research stage hands the planner, and what every later stage
cites.

Every fact is a record: an id, the page it came from, and an exact quote, cut out of the saved
page text by offsets (passages.py), with a link that opens the page at the quote. The outline
and the draft cite fact ids, never URLs a model typed; code turns ids into links. verify()
checks every quote against the saved page text, so a brief edited by hand, or a page whose text
changed, can't pass a quote the page doesn't hold."""

from bisect import bisect_right
from collections.abc import Mapping
from datetime import date
from typing import Literal
from urllib.parse import quote as percent

import psycopg
from pydantic import BaseModel, ConfigDict

from blogwriter import passages, sources, web

Origin = Literal["autocomplete", "model"]  # a search box's suggestion, or the model's idea


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Keyword(_Model):
    text: str
    origin: Origin


class Question(_Model):
    id: str  # q1, q2, ...
    text: str
    origin: Origin
    # Asks about a disease: the post may report what a source says, never that the food
    # prevents, treats or cures it.
    risky: bool = False
    facts: list[str] = []  # the facts that help answer it; none: no source does


class Competitor(_Model):
    """One of the top results for the main keyword: an article the post competes with."""

    rank: int  # in the search's results
    url: str
    title: str
    source: sources.Kind
    tier: int | None
    status: web.Status  # read: its headings and text were seen
    reason: str | None = None
    headings: list[str] = []
    covers: list[str] = []  # what it covers, as the model summed it up


class Source(_Model):
    id: str  # s1, s2, ...: the most trusted first
    page_id: int
    url: str  # where the page was read, after redirects
    title: str | None
    site: str | None
    source: sources.Kind
    tier: int
    published: date | None
    format: web.Format
    sha256: str  # of the page text the quotes were cut from
    flags: list[str] = []  # what the reader noticed: text aimed at a model, truncation
    facts: list[str] = []


class Fact(_Model):
    id: str  # f1, f2, ...: what the outline and the draft cite
    source: str  # the Source's id
    page_id: int
    start: int  # the quote's place in the page text
    end: int
    quote: str  # the page's own words: passages.quote(text, start, end)
    link: str  # the page, opened at the quote where the browser can
    pdf_page: int | None = None
    point: str  # what the quote says, in the model's words: a label, not evidence
    question: str | None = None  # the question it helps answer


class Gaps(_Model):
    """What the top articles leave out, as the model judged it from their headings."""

    questions: list[str] = []  # ids of questions none of them answers
    other: list[str] = []


class Usage(_Model):
    searches: int
    pages_read: int
    pages_failed: int
    pages_skipped: int


class Brief(_Model):
    topic: str
    language: Literal["en", "hinglish"]
    audience: str
    target_words: int
    main_keyword: str
    subject: list[str]  # the names a passage had to use to count as about the post
    keywords: list[Keyword]
    questions: list[Question]
    competitors: list[Competitor]
    gaps: Gaps
    sources: list[Source]
    facts: list[Fact]
    angle: str
    notes: list[str]  # for the person approving: few sources, unanswered questions, flags
    usage: Usage


def link(url: str, quote: str, fmt: web.Format, pdf_page: int | None) -> str:
    """URL opened at QUOTE: a text fragment for a web page (#:~:text=, which Chrome, Edge and
    Safari scroll to and highlight), the page number for a PDF. A fragment that no longer
    matches still opens the page."""
    if fmt == "pdf" and pdf_page is not None:
        return f"{url}#page={pdf_page}"
    if fmt != "html":
        return url
    words = quote.split()
    if len(words) <= 8:
        fragment = _fragment(quote)
    else:
        fragment = f"{_fragment(' '.join(words[:4]))},{_fragment(' '.join(words[-4:]))}"
    return f"{url}#:~:text={fragment}"


def _fragment(text: str) -> str:
    # Commas and dashes separate a fragment's parts, so they're percent-encoded too.
    return percent(text, safe="").replace("-", "%2D")


def pdf_page(page_starts: list[int] | tuple[int, ...], offset: int) -> int | None:
    """The PDF page (from 1) that OFFSET in the text is on."""
    return bisect_right(page_starts, offset) if page_starts else None


def verify(brief: Brief, texts: Mapping[int, str]) -> list[str]:
    """What doesn't hold: a source whose page text changed, a quote that isn't the page's text
    at its offsets, a fact citing a source the brief doesn't have. TEXTS: page id -> saved
    text. Empty: every quote is the page's own words."""
    problems = []
    by_id = {s.id: s for s in brief.sources}
    for s in brief.sources:
        text = texts.get(s.page_id)
        if text is None:
            problems.append(f"{s.id}: page {s.page_id} has no saved text")
        elif web.digest(text) != s.sha256:
            problems.append(f"{s.id}: page {s.page_id}'s text changed since the brief")
    for f in brief.facts:
        source = by_id.get(f.source)
        if source is None or source.page_id != f.page_id:
            problems.append(f"{f.id}: cites {f.source}, which isn't page {f.page_id}")
            continue
        text = texts.get(f.page_id)
        if text is not None and passages.quote(text, f.start, f.end) != f.quote:
            problems.append(f"{f.id}: the quote isn't the page's text at {f.start}-{f.end}")
    return problems


async def texts(conn: psycopg.AsyncConnection, page_ids: list[int]) -> dict[int, str]:
    """The saved text of each page."""
    cur = await conn.execute(
        "SELECT page_id, text FROM pages WHERE page_id = ANY(%s) AND text IS NOT NULL",
        (page_ids,),
    )
    return dict(await cur.fetchall())


async def check(conn: psycopg.AsyncConnection, brief: Brief) -> list[str]:
    """verify() against the pages saved in Postgres."""
    return verify(brief, await texts(conn, [s.page_id for s in brief.sources]))
