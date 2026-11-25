"""The research stage (F2): from a topic to a content brief.

Code runs the research; a model makes the judgements inside it.

1. plan (model): the main keyword, the subject and its other names, a few phrases readers type,
   the questions they ask, and queries that would find evidence.
2. suggestions: what a search box offers for the main keyword, the phrases and a few question
   openers. Real searches, so they're the brief's keywords and questions first; the model's
   ideas fill in, marked as such.
3. searches: the main keyword as a reader types it (what ranks: the top 5 articles), and each
   evidence query once per site group (sources.SITE_GROUPS), so government and research pages
   fill the results instead of brand blogs.
4. reading: the top 5 articles and up to 12 evidence pages, those naming the subject first.
5. facts (model, one call per page): code picks the passages that best match the keywords and
   questions (BM25) among those naming the subject; the model answers with sentence numbers and
   a one-line point; code cuts the quote out of the page (passages.py).
6. one more round for questions no fact answers: a search for each, limited to all the trusted
   sites, two new pages each. That's the agent's loop: look at what's missing, go and find it,
   stop after one round.
7. coverage (model): what each top article covers, which questions none of them answers.
8. angle (model): what this post will do that they don't.

Every step is saved, so a stage that runs again asks and fetches nothing twice. The model never
chooses a URL: code picks pages from search results, so text in a page can't send the agent
anywhere. A model misled by a page can only pick the wrong sentences, and those are still the
page's own words, which the fact-checker reads."""

import asyncio
import json
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any

import httpx2 as httpx
from openai.types.chat import ChatCompletion
from pydantic import BaseModel, ConfigDict, ValidationError

from blogwriter import brand, jobs, passages, search, web
from blogwriter.brief import (
    Brief,
    Competitor,
    Fact,
    Gaps,
    Keyword,
    Question,
    Source,
    Usage,
    link,
    pdf_page,
    verify,
)
from blogwriter.sources import SITE_GROUPS
from blogwriter.tools import BudgetSpent, Tools
from blogwriter.tools import Source as Read

COMPETITORS = 5  # the spec: what the top 5 articles cover
EVIDENCE_PAGES = 12  # read for facts, besides the top articles
GAP_QUESTIONS = 3  # questions no fact answers, searched for once more
GAP_PAGES = 2  # new pages read for each
PASSAGES = 3  # per page, ~300 words: llama3.2 has a 4,096-token context
FACTS_PER_PAGE = 4
MIN_FACT_WORDS = 6  # shorter: a heading or a label, not a fact
MIN_SOURCES, MAX_SOURCES = 8, 15  # the spec: 8-15 source pages
MAX_KEYWORDS, MIN_KEYWORDS = 10, 5  # the spec: 5-10 related keywords
MAX_QUESTIONS, SEARCHED_QUESTIONS = 10, 6  # at most 6 from the search box, the rest the model's
ALL_SITES = tuple(d for group in SITE_GROUPS.values() for d in group)

# Openers that make a search box suggest questions: "is sattu good for" -> "... diabetics".
OPENERS = {
    "en": ("is {s} good for", "how to make {s}", "can we eat {s}"),
    "hinglish": ("is {s} good for", "how to make {s}", "{s} khane ke"),
}
# Questions about a disease: readers ask them ("is sattu good for diabetes", "for kidney
# patients"), but a food brand may never say a food prevents, treats or cures one (FSSAI
# Advertising and Claims Regulations, 2018, reg. 10(1)). The brief marks them for the outline.
_DISEASE = re.compile(
    r"\b(?:diabet\w*|sugar patients?|kidney|liver|cancer|tumou?r|blood pressure|bp|hypertension"
    r"|cholesterol|heart|cardiac|thyroid|pcos|pcod|cur(?:e|es|ing)|treat\w*|immunity|disease\w*"
    r"|constipation|piles|ulcers?|acidity|gastric|loose motions?|diarrh\w*|uric acid|anaemia"
    r"|anemia|arthritis|asthma|fever|jaundice|patients?)\b",
    re.I,
)
_QUESTION = re.compile(
    r"^(?:is|are|can|could|does|do|did|how|what|why|which|when|where|should|will|kya|kaise|kab"
    r"|kitna|kyun)\b"
)


async def run(ctx: jobs.StageContext) -> dict:
    """The stage's runner: the brief, as JSON."""
    async with web.Reader(ctx.settings) as reader, search.make_client() as client:
        made = await research(ctx, Tools(ctx, reader, client))
    return made.model_dump(mode="json")


# The plan


class Plan(BaseModel):
    main_keyword: str
    subject: str
    other_names: list[str]
    seeds: list[str]
    questions: list[str]
    evidence_queries: list[str]
    fallback: bool = False  # the model's plan was unusable; this one is from the topic's words


PLAN_VERSION = "2"
PLAN_SYSTEM = """You plan the research for a blog post. Reply with JSON only.
- main_keyword: the 2 to 5 word phrase a reader would type into Google to find this post, in \
lower case.
- subject: the food or ingredient the post is about, in 1 to 3 words, lower case (e.g. "sattu").
- other_names: up to 4 other names sources use for exactly this food (English, Hindi, \
scientific), not for related foods or other foods made from the same ingredient.
- seeds: up to 3 short phrases readers start typing when they search about the topic.
- questions: 5 to 8 questions readers ask about the topic, one sentence each.
- evidence_queries: 3 search queries that would find facts for the post in nutrition research \
and government sources: nutrient content, studies, dietary guidelines, how it is made. No \
site: operators."""

_STRINGS = {"type": "array", "items": {"type": "string"}}
PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "main_keyword": {"type": "string"},
        "subject": {"type": "string"},
        "other_names": _STRINGS,
        "seeds": _STRINGS,
        "questions": _STRINGS,
        "evidence_queries": _STRINGS,
    },
    "required": [
        "main_keyword",
        "subject",
        "other_names",
        "seeds",
        "questions",
        "evidence_queries",
    ],
    "additionalProperties": False,
}


async def _plan(ctx: jobs.StageContext, profile: brand.Profile, audience: str) -> dict:
    post = ctx.post
    language = (
        "Hinglish (Hindi in Latin letters, mixed with English): give main_keyword and seeds as"
        " Indian readers type them, in English or Hinglish; questions in English"
        if post.language == "hinglish"
        else "English"
    )
    products = ", ".join(p.name for p in profile.products)
    user = (
        f"Topic: {post.topic}\nLanguage: {language}\nReaders: {audience}\n"
        f"Brand: {profile.name}, which sells {products}\nLength: {post.target_words} words"
    )
    reply = await ctx.chat(
        [{"role": "system", "content": PLAN_SYSTEM}, {"role": "user", "content": user}],
        role="research",
        prompt="research-plan",
        version=PLAN_VERSION,
        max_tokens=600,
        response_format=_schema("plan", PLAN_SCHEMA),
    )
    return clean_plan(_json(reply), post.topic).model_dump()


def clean_plan(data: dict | None, topic: str) -> Plan:
    """The model's plan, tidied and capped; a plan from the topic's words if it gave none.
    site: operators are dropped: code chooses the sites."""
    data = data or {}

    def phrase(value: Any, words: int = 6) -> str:
        if not isinstance(value, str):
            return ""
        value = re.sub(r"\bsite:\S+", " ", value.lower())
        value = re.sub(r"[^\w\s'’-]", " ", value)
        return " ".join(value.split()[:words])

    def phrases(value: Any, n: int, words: int = 6) -> list[str]:
        if not isinstance(value, list):
            return []
        return list(dict.fromkeys(p for p in (phrase(v, words) for v in value) if p))[:n]

    def question(value: Any) -> str:
        text = " ".join(value.split()[:30]) if isinstance(value, str) else ""
        if not re.search(r"[^\W\d_]", text):
            return ""
        return as_question(text)

    words = phrase(topic.split(":")[0], 5)
    main = phrase(data.get("main_keyword")) or words
    subject = phrase(data.get("subject"), 3) or main.split()[0]
    evidence = phrases(data.get("evidence_queries"), 3, 10) or [
        f"{subject} nutrition",
        f"{subject} health research",
    ]
    asked = [q for q in (question(v) for v in data.get("questions") or []) if q]
    return Plan(
        main_keyword=main,
        subject=subject,
        other_names=[n for n in phrases(data.get("other_names"), 4, 4) if n != subject],
        seeds=phrases(data.get("seeds"), 3),
        questions=list(dict.fromkeys(asked))[:8],
        evidence_queries=evidence,
        fallback=not data,
    )


def subject_names(plan: Plan, profile: brand.Profile) -> tuple[passages.Subject, bool]:
    """The names a passage must use to be about the post, and whether they're the brand's:
    the brand's `names` for a food the subject names ("sattu drink" -> sattu's), else the
    model's other names."""
    owned = [key for key in profile.names if passages.Subject([key]).named_in(plan.subject)]
    if owned:
        names = [n for key in owned for n in (key, *profile.names[key])]
        return passages.Subject([plan.subject, *names]), True
    return passages.Subject([plan.subject, *plan.other_names]), False


def as_question(text: str) -> str:
    text = text.strip().rstrip("?.! ")
    return f"{text[:1].upper()}{text[1:]}?"


# Keywords and questions


def suggest_queries(plan: Plan, language: str) -> list[str]:
    openers = (o.format(s=plan.subject) for o in OPENERS.get(language, OPENERS["en"]))
    return list(dict.fromkeys([plan.main_keyword, *plan.seeds, *openers]))


def pick_keywords(
    plan: Plan, suggested: Sequence[Sequence[str]], subject: passages.Subject
) -> list[Keyword]:
    """Suggestions that name the subject and aren't questions, those suggested for more of the
    queries first; then the model's seeds and the subject's other names, up to MIN_KEYWORDS."""
    counts: Counter[str] = Counter()
    for found in suggested:
        for text in dict.fromkeys(found):
            if text != plan.main_keyword and not _QUESTION.match(text) and subject.named_in(text):
                counts[text] += 1
    order = {text: i for i, text in enumerate(counts)}  # first seen
    top = sorted(counts, key=lambda t: (-counts[t], order[t]))[:MAX_KEYWORDS]
    keywords = [Keyword(text=t, origin="autocomplete") for t in top]
    for text in [*plan.seeds, *subject.names[1:]]:
        if len(keywords) >= MIN_KEYWORDS:
            break
        if text != plan.main_keyword and text not in {k.text for k in keywords}:
            keywords.append(Keyword(text=text, origin="model"))
    return keywords


def pick_questions(
    plan: Plan, suggested: Sequence[Sequence[str]], subject: passages.Subject
) -> list[Question]:
    """Questions a search box suggested (naming the subject), each query's in turn so one
    opener doesn't fill the list, then the model's; one of each near-duplicate (the same
    words, mostly). Those that ask about a disease are marked risky."""
    lists = [
        [as_question(t) for t in found if _QUESTION.match(t) and subject.named_in(t)]
        for found in suggested
    ]
    searched = [q for row in zip_longest(*lists) for q in row if q is not None]
    kept: list[tuple[str, str, set[str]]] = []
    for text, origin in [
        *((t, "autocomplete") for t in _distinct(searched)[:SEARCHED_QUESTIONS]),
        *((t, "model") for t in plan.questions),
    ]:
        words = set(passages.terms(text))
        if all(_overlap(words, other) < 0.7 for _, _, other in kept):
            kept.append((text, origin, words))
    return [
        Question(id=f"q{i}", text=text, origin=origin, risky=bool(_DISEASE.search(text)))  # type: ignore[arg-type]
        for i, (text, origin, _) in enumerate(kept[:MAX_QUESTIONS], 1)
    ]


def _distinct(texts: list[str]) -> list[str]:
    kept: list[tuple[str, set[str]]] = []
    for text in texts:
        words = set(passages.terms(text))
        if all(_overlap(words, other) < 0.7 for _, other in kept):
            kept.append((text, words))
    return [t for t, _ in kept]


def _overlap(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 1.0


# Pages


def choose(
    found: Sequence[Sequence[search.Hit]], subject: passages.Subject, skip: set[str], n: int
) -> list[search.Hit]:
    """N pages to read from several searches' results: those whose title, snippet or address
    names the subject first, then each search's best in turn (so no one search fills the
    list), the most trusted first within a search. SKIP: chosen already."""
    ranked = []
    for j, hits in enumerate(found):
        readable = sorted((h for h in hits if h.tier is not None), key=lambda h: (h.tier, h.rank))
        for i, h in enumerate(readable):
            named = subject.named_in(f"{h.title} {h.snippet} {h.url}")
            ranked.append(((not named, i, j), h))
    out, seen = [], set(skip)
    for _, h in sorted(ranked, key=lambda pair: pair[0]):
        if h.url not in seen:
            seen.add(h.url)
            out.append(h)
    return out[:n]


async def _read(tools: Tools, urls: Sequence[str]) -> tuple[dict[str, Read], int]:
    """URLS read at once; and how many the page budget left unread."""

    async def one(url: str) -> tuple[str, Read | None]:
        try:
            return url, await tools.read(url)
        except BudgetSpent:
            return url, None

    results = await asyncio.gather(*(one(u) for u in urls))
    return {u: r for u, r in results if r is not None}, sum(r is None for _, r in results)


# Facts


FACTS_VERSION = "2"
FACTS_SYSTEM = f"""You pick facts from a source page for a blog post. Reply with JSON only.
{web.DATA_RULE}
The page excerpt has one sentence per line, after its number: "s12: ...".
Pick up to {FACTS_PER_PAGE} facts a careful writer could use: numbers, research findings, \
definitions, official recommendations, how the food is made or used. Skip opinions, \
advertising, citations, and anything not about the topic.
For each fact:
- first and last: the numbers of its first and last sentence (the same number for one \
sentence; at most 3 sentences in a row)
- point: what those sentences say, in at most 15 words, adding nothing they don't say
- question: the number of the reader question it helps answer, or 0
If nothing in the excerpt is useful, reply {{"facts": []}}."""

FACTS_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "first": {"type": "integer"},
                    "last": {"type": "integer"},
                    "point": {"type": "string"},
                    "question": {"type": "integer"},
                },
                "required": ["first", "last", "point", "question"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["facts"],
    "additionalProperties": False,
}


class _Pick(BaseModel):
    model_config = ConfigDict(extra="ignore")

    first: int
    last: int | None = None
    point: str = ""
    question: int = 0


@dataclass(frozen=True, slots=True)
class Context:
    """What every fact call is told about the post."""

    topic: str
    query: list[str]  # what passages are scored against: keywords and questions
    subject: passages.Subject
    questions: list[Question]


async def _facts(ctx: jobs.StageContext, read: Read, about: Context) -> dict:
    page = read.page
    assert page.text is not None
    sents = passages.sentences(page.text, page.format)
    picked = passages.best(sents, about.query, about.subject, PASSAGES)
    if not picked:
        names = ", ".join(about.subject.names)
        return {"facts": [], "skipped": f"no passage names {names} and matches the keywords"}
    shown = {sents[i].n: sents[i] for window in picked for i in window}
    numbered = "\n".join(f"{i}. {q.text}" for i, q in enumerate(about.questions, 1))
    excerpt = passages.excerpt(sents, picked)
    user = (
        f"Topic: {about.topic}\n\nReader questions:\n{numbered or '(none)'}\n\n"
        + web.as_data(excerpt, ref=f"p{read.page_id}", url=page.final_url or page.url,
                      tier=page.tier)
    )  # fmt: skip
    reply = await ctx.chat(
        [{"role": "system", "content": FACTS_SYSTEM}, {"role": "user", "content": user}],
        role="research",
        prompt="research-facts",
        version=FACTS_VERSION,
        max_tokens=400,
        response_format=_schema("facts", FACTS_SCHEMA),
    )
    data = _json(reply)
    if data is None:
        return {"facts": [], "error": "the model's reply wasn't JSON"}
    kept, dropped = picks(data, shown, len(about.questions))
    return {"facts": kept, "dropped": dropped}


def picks(data: dict, shown: dict[int, passages.Sentence], questions: int) -> tuple[list, int]:
    """The model's picks as quotes' offsets, and how many were dropped. A pick must start at a
    sentence it was shown, runs at most 3 sentences, and stops at the first one it wasn't
    shown or another pick took. Under MIN_FACT_WORDS words it's a heading or a label (a page
    title comes first in its text), not a fact."""
    items = data.get("facts")
    if not isinstance(items, list):
        return [], 0
    kept: list[dict] = []
    taken: set[int] = set()
    dropped = 0
    for item in items:
        try:
            p = _Pick.model_validate(item)
        except ValidationError:
            dropped += 1
            continue
        first, last = sorted((p.first, p.first if p.last is None else p.last))
        run: list[int] = []
        for k in range(first, min(last, first + 2) + 1):
            if k not in shown or k in taken:
                break
            run.append(k)
        if (
            not run
            or sum(shown[k].words for k in run) < MIN_FACT_WORDS
            or len(kept) == FACTS_PER_PAGE
        ):
            dropped += 1
            continue
        taken.update(run)
        point = " ".join(web.clean(p.point, []).split())[:200] or shown[run[0]].text[:120]
        kept.append(
            {
                "start": shown[run[0]].start,
                "end": shown[run[-1]].end,
                "point": point,
                "question": f"q{p.question}" if 1 <= p.question <= questions else None,
            }
        )
    return kept, dropped


async def _all_facts(
    ctx: jobs.StageContext, reads: Sequence[Read], about: Context
) -> dict[int, dict]:
    """Each read page's facts (a step per page), a few model calls at once."""
    gate = asyncio.Semaphore(ctx.settings.research_calls_at_once)

    async def one(read: Read) -> tuple[int, dict]:
        assert read.page_id is not None
        async with gate:
            found = await ctx.step(f"facts:{read.page_id}", lambda: _facts(ctx, read, about))
        return read.page_id, found

    readable = [r for r in reads if r.page_id is not None and r.page.status == "read"]
    return dict(await asyncio.gather(*(one(r) for r in readable)))


# The top articles


COVERAGE_VERSION = "1"
COVERAGE_SYSTEM = f"""You compare the articles that rank first for a search. Reply with JSON \
only.
{web.DATA_RULE}
Each article shows its title and headings, or its opening, or the search engine's snippet.
- articles: for each article number, what it covers, in up to 5 short phrases.
- unanswered: the numbers of the reader questions that none of the articles answers.
- missing: up to 3 things a reader would want that the articles leave out."""

COVERAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "articles": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"article": {"type": "integer"}, "covers": _STRINGS},
                "required": ["article", "covers"],
                "additionalProperties": False,
            },
        },
        "unanswered": {"type": "array", "items": {"type": "integer"}},
        "missing": _STRINGS,
    },
    "required": ["articles", "unanswered", "missing"],
    "additionalProperties": False,
}


async def _coverage(
    ctx: jobs.StageContext, top: Sequence[tuple[search.Hit, Read | None]], questions: list[Question]
) -> dict:
    """What each top article covers, and which questions none answers."""
    if not top:
        return {"covers": [], "unanswered": [], "missing": []}
    blocks = []
    for i, (hit, read) in enumerate(top, 1):
        page = read.page if read else None
        if page and page.headings:
            body = "Headings:\n" + "\n".join(page.headings[:25])
        elif page and page.text:
            body = "Opening: " + " ".join(page.text.split()[:80])
        else:
            body = f"Snippet: {hit.snippet}"
        text = f"Title: {hit.title}\n{body}"
        blocks.append(
            f"Article {i}:\n" + web.as_data(text, ref=f"a{i}", url=hit.url, tier=hit.tier)
        )
    numbered = "\n".join(f"{i}. {q.text}" for i, q in enumerate(questions, 1))
    user = f"Reader questions:\n{numbered or '(none)'}\n\n" + "\n\n".join(blocks)
    reply = await ctx.chat(
        [{"role": "system", "content": COVERAGE_SYSTEM}, {"role": "user", "content": user}],
        role="research",
        prompt="research-coverage",
        version=COVERAGE_VERSION,
        max_tokens=700,
        response_format=_schema("coverage", COVERAGE_SCHEMA),
    )
    data = _json(reply) or {}
    covers: list[list[str]] = [[] for _ in top]
    for item in data.get("articles") or []:
        if isinstance(item, dict) and isinstance(n := item.get("article"), int):
            if 1 <= n <= len(top) and isinstance(item.get("covers"), list):
                covers[n - 1] = _lines(item["covers"], 5, 100)
    unanswered = [
        f"q{n}"
        for n in data.get("unanswered") or []
        if isinstance(n, int) and 1 <= n <= len(questions)
    ]
    return {
        "covers": covers,
        "unanswered": list(dict.fromkeys(unanswered)),
        "missing": _lines(data.get("missing"), 3, 200),
    }


# The angle


ANGLE_VERSION = "1"
ANGLE_SYSTEM = f"""You choose the angle of a blog post: what will make it more useful than the \
articles that rank now. Reply with JSON only: {{"angle": "..."}}, two or three sentences in \
plain words, no hype. Build it on what the top articles leave out and on the facts found. Don't \
promise health effects the facts don't state.
{web.DATA_RULE}"""
ANGLE_SCHEMA = {
    "type": "object",
    "properties": {"angle": {"type": "string"}},
    "required": ["angle"],
    "additionalProperties": False,
}


async def _angle(
    ctx: jobs.StageContext,
    profile: brand.Profile,
    audience: str,
    plan: Plan,
    questions: list[Question],
    gaps: Gaps,
    facts: list[Fact],
) -> dict:
    by_id = {q.id: q.text for q in questions}
    left_out = [by_id[q] for q in gaps.questions if q in by_id] + gaps.other
    notes = "\n".join(
        ["What the top articles leave out:", *(f"- {x}" for x in left_out or ["(not known)"]),
         "", "Facts found:", *(f"- {f.point}" for f in facts[:15])]
    )  # fmt: skip
    products = ", ".join(p.name for p in profile.products)
    user = (
        f"Topic: {ctx.post.topic}\nReaders: {audience}\nBrand: {profile.name}, which sells"
        f" {products}\nMain keyword: {plan.main_keyword}\n\n"
        + web.as_data(notes, ref="research-notes", url="(the pages read)", tier=None)
    )
    reply = await ctx.chat(
        [{"role": "system", "content": ANGLE_SYSTEM}, {"role": "user", "content": user}],
        role="research",
        prompt="research-angle",
        version=ANGLE_VERSION,
        max_tokens=250,
        response_format=_schema("angle", ANGLE_SCHEMA),
    )
    angle = (_json(reply) or {}).get("angle")
    return {"angle": " ".join(angle.split())[:700] if isinstance(angle, str) else ""}


# The stage


async def research(ctx: jobs.StageContext, tools: Tools) -> Brief:
    post = ctx.post
    profile = await ctx.profile()
    audience = post.audience or profile.audience
    notes: list[str] = []

    await ctx.say("planning")
    plan = Plan.model_validate(await ctx.step("plan", lambda: _plan(ctx, profile, audience)))
    if plan.fallback:
        notes.append("the model's research plan wasn't usable; one from the topic's words was used")
    subject, from_brand = subject_names(plan, profile)

    await ctx.say("finding what readers search for")
    suggested = [await tools.suggest(q) for q in suggest_queries(plan, post.language)]
    keywords = pick_keywords(plan, suggested, subject)
    questions = pick_questions(plan, suggested, subject)
    about = Context(
        topic=post.topic,
        query=[plan.main_keyword, *(k.text for k in keywords), *(q.text for q in questions)],
        subject=subject,
        questions=questions,
    )

    await ctx.say("searching")
    ranking = await tools.results(plan.main_keyword)
    evidence: list[list[search.Hit]] = []
    try:
        for query in plan.evidence_queries:
            for domains in SITE_GROUPS.values():
                evidence.append(await tools.search(query, domains))
    except BudgetSpent as e:
        notes.append(f"searching stopped early: {e}")
    top = [h for h in ranking if h.tier is not None][:COMPETITORS]
    chosen = choose(evidence, subject, {h.url for h in top}, EVIDENCE_PAGES)

    await ctx.say(f"reading {len(top) + len(chosen)} pages")
    reads, unread = await _read(tools, [h.url for h in [*top, *chosen]])
    await ctx.say(
        f"picking facts from {sum(r.page.status == 'read' for r in reads.values())} pages"
    )
    found = await _all_facts(ctx, list(reads.values()), about)

    # One more round for the questions no fact answers. Checked before each search: a page
    # found for one question can answer another.
    searched = 0
    for q in questions:
        answered = {f["question"] for out in found.values() for f in out["facts"]}
        if searched == GAP_QUESTIONS or q.id in answered:
            continue
        searched += 1
        await ctx.say(f"looking for an answer to {q.id}")
        try:
            hits = await tools.search(q.text.rstrip("?"), ALL_SITES)
        except BudgetSpent as e:
            notes.append(f"searching stopped early: {e}")
            break
        except (search.SearchFailed, httpx.HTTPError) as e:
            # An extra round: the brief is complete without it, so a rate-limited search
            # ends it instead of failing the stage. (The searches above are the brief's
            # basis: if one fails, the stage is tried again later.)
            notes.append(f"the search for unanswered questions failed, so it stopped: {e}")
            break
        more, spent = await _read(tools, [h.url for h in hits if h.url not in reads][:GAP_PAGES])
        reads |= more
        unread += spent
        found |= await _all_facts(ctx, list(more.values()), about)
    if unread:
        notes.append(f"the page budget ran out: {unread} chosen pages weren't read")

    await ctx.say("comparing the top articles")
    pairs = [(h, reads.get(h.url)) for h in top]
    coverage = await ctx.step("coverage", lambda: _coverage(ctx, pairs, questions))
    competitors = [
        Competitor(
            rank=h.rank,
            url=h.url,
            title=h.title,
            source=h.source,
            tier=h.tier,
            status=r.page.status if r else "skipped",
            reason=r.page.reason if r else "the page budget ran out",
            headings=list(r.page.headings[:25]) if r else [],
            covers=coverage["covers"][i] if i < len(coverage["covers"]) else [],
        )
        for i, (h, r) in enumerate(pairs)
    ]
    gaps = Gaps(questions=coverage["unanswered"], other=coverage["missing"])

    sources, facts = assemble(list(reads.values()), found)
    for q in questions:
        q.facts = [f.id for f in facts if f.question == q.id]
    if not facts:
        raise jobs.Permanent(
            "research found no facts to write from: no page it read names the subject"
            f" ({', '.join(subject.names)}); try a topic with a clearer subject"
        )

    await ctx.say("choosing the angle")
    angle = await ctx.step(
        "angle", lambda: _angle(ctx, profile, audience, plan, questions, gaps, facts)
    )

    notes += _notes(sources, questions, keywords, found, angle["angle"], subject, from_brand)
    made = Brief(
        topic=post.topic,
        language=post.language,  # type: ignore[arg-type]
        audience=audience,
        target_words=post.target_words,
        main_keyword=plan.main_keyword,
        subject=list(subject.names),
        keywords=keywords,
        questions=questions,
        competitors=competitors,
        gaps=gaps,
        sources=sources,
        facts=facts,
        angle=angle["angle"],
        notes=notes,
        usage=await _usage(ctx),
    )
    texts = {r.page_id: r.page.text for r in reads.values() if r.page_id and r.page.text}
    if problems := verify(made, texts):
        raise jobs.Permanent("the brief's quotes don't match their pages: " + "; ".join(problems))
    return made


def assemble(reads: Sequence[Read], found: dict[int, dict]) -> tuple[list[Source], list[Fact]]:
    """The pages that gave facts as sources, the most trusted first (then those with more
    facts), at most MAX_SOURCES; their facts in page order, numbered."""
    useful = [r for r in reads if r.page_id in found and found[r.page_id]["facts"]]
    useful.sort(key=lambda r: (r.page.tier or 9, -len(found[r.page_id]["facts"]), r.page_id))
    sources: list[Source] = []
    facts: list[Fact] = []
    for i, r in enumerate(useful[:MAX_SOURCES], 1):
        page, page_id = r.page, r.page_id
        assert page_id is not None and page.text is not None and page.tier is not None
        url = page.final_url or page.url
        ids = []
        for pick in sorted(found[page_id]["facts"], key=lambda p: p["start"]):
            quote = passages.quote(page.text, pick["start"], pick["end"])
            number = pdf_page(page.page_starts, pick["start"]) if page.format == "pdf" else None
            fact = Fact(
                id=f"f{len(facts) + 1}",
                source=f"s{i}",
                page_id=page_id,
                start=pick["start"],
                end=pick["end"],
                quote=quote,
                link=link(url, quote, page.format or "text", number),
                pdf_page=number,
                point=pick["point"],
                question=pick["question"],
            )
            facts.append(fact)
            ids.append(fact.id)
        sources.append(
            Source(
                id=f"s{i}",
                page_id=page_id,
                url=url,
                title=page.title,
                site=page.site,
                source=page.source,
                tier=page.tier,
                published=page.published,
                format=page.format or "text",
                sha256=web.digest(page.text),
                flags=list(page.flags),
                facts=ids,
            )
        )
    return sources, facts


def _notes(
    sources: list[Source],
    questions: list[Question],
    keywords: list[Keyword],
    found: dict[int, dict],
    angle: str,
    subject: passages.Subject,
    from_brand: bool,
) -> list[str]:
    """What the person approving the outline should know about the research."""
    notes = []
    if len(sources) < MIN_SOURCES:
        notes.append(f"only {len(sources)} sources gave facts; the spec asks for 8 to 15")
    if not any(s.tier == 1 for s in sources):
        notes.append("no government, research or institute source gave a fact")
    if unanswered := [q.id for q in questions if not q.facts]:
        notes.append(
            f"no source answers {', '.join(unanswered)}: the outline should leave them out, or"
            " the writer marks them as gaps"
        )
    if risky := [q.id for q in questions if q.risky]:
        notes.append(
            f"{', '.join(risky)} ask about a disease: the post may report what a source says, but"
            " never that the food prevents, treats or cures it (FSSAI reg. 10(1))"
        )
    if not from_brand and len(subject.names) > 1:
        notes.append(
            f"the subject's other names are the model's ({', '.join(subject.names[1:])}): check"
            " them; `names` in brand.yaml fixes them for the brand's foods"
        )
    if guessed := [k.text for k in keywords if k.origin == "model"]:
        notes.append(f"keywords the model suggested, not a search box: {', '.join(guessed)}")
    if len(keywords) < MIN_KEYWORDS:
        notes.append(f"only {len(keywords)} related keywords; the spec asks for 5 to 10")
    if failed := sum("error" in out for out in found.values()):
        notes.append(f"{failed} pages' fact picks weren't JSON and gave no facts")
    if dropped := sum(out.get("dropped", 0) for out in found.values()):
        notes.append(
            f"{dropped} picks were dropped: sentences the model wasn't shown, or too short to be"
            " a fact (a heading)"
        )
    if not angle:
        notes.append("the model gave no angle: write one when you review the outline")
    for s in sources:
        for flag in s.flags:
            if not flag.startswith(("cut to", "only the first")):
                notes.append(f"{s.id} ({s.url}): {flag}")
    return notes


async def _usage(ctx: jobs.StageContext) -> Usage:
    cur = await ctx.conn.execute(
        "SELECT (SELECT count(*) FROM searches WHERE post_id = %(p)s),"
        " count(*) FILTER (WHERE status = 'read'), count(*) FILTER (WHERE status = 'failed'),"
        " count(*) FILTER (WHERE status = 'skipped') FROM pages WHERE post_id = %(p)s",
        {"p": ctx.post.post_id},
    )
    searches, read, failed, skipped = await cur.fetchone()  # type: ignore[misc]
    return Usage(searches=searches, pages_read=read, pages_failed=failed, pages_skipped=skipped)


# Helpers


def _schema(name: str, schema: dict) -> dict:
    return {"type": "json_schema", "json_schema": {"name": name, "schema": schema, "strict": True}}


def _json(reply: ChatCompletion) -> dict | None:
    try:
        data = json.loads(reply.choices[0].message.content or "")
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _lines(value: Any, n: int, chars: int) -> list[str]:
    if not isinstance(value, list):
        return []
    out = (" ".join(web.clean(v, []).split())[:chars] for v in value if isinstance(v, str))
    return [v for v in out if v][:n]
