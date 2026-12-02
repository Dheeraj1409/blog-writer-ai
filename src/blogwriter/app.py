"""The review page (Topic 13): the person's side of the pipeline, in a browser. `blogwriter serve`
runs it on http://127.0.0.1:8095.

GET  /                               the posts and their status; a form to queue a new one
POST /posts                          queue a post: a brand, a topic, a language, a length
GET  /posts/{id}                     one post, at whatever stage it's at (below)
POST /posts/{id}/outline             approve the outline, as it is or as edited (its YAML)
POST /posts/{id}/replan              send the outline back to the planner with a note
POST /posts/{id}/pick                pick a picture's option
POST /posts/{id}/edit                save an edit of the draft; the worker checks it again
POST /posts/{id}/approve             the final approval (past fixes before publishing: "anyway")
POST /posts/{id}/retry               queue a failed post again
GET  /posts/{id}/images/{image_id}   an image option, to look at before picking

A post's page shows what a person needs at its stage: the brief; the outline with each fact's
source and quote, to approve, edit or send back; then the draft sentence by sentence, each
factual one beside the lines that support it and the checkers' verdicts (the spec's "which
source supported which sentence"), the fixes, the pictures to pick, the scorecard, the edit form
and the approval; then the WordPress draft's preview link.

No JavaScript: the pages are HTML forms rendered here, by Jinja2 with autoescape on, and the
Content-Security-Policy allows no script at all. Much of what they show is text from web pages
(the quotes) and from models: escaped, and with nothing allowed to run, none of it can act. A
page whose post is being worked on reloads itself every few seconds (a meta refresh).

It has no login: it listens on 127.0.0.1, for the person at this computer. Two checks keep other
web pages from acting through that person's browser: a POST's Origin, when the browser sends one
(they all do for a form), must be this server (cross-site request forgery), and the Host must be
this server's name (DNS rebinding: an attacker's name that resolves to 127.0.0.1).

Each request opens its own connection: one person, a few requests a minute, and nothing to
repair when Postgres restarts. The page and the CLI share their code (review.py, outline.py,
images.py, jobs.py), so an action does the same from either."""

import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Annotated, Any
from urllib.parse import urlsplit

import psycopg
from fastapi import Depends, FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, PackageLoader, select_autoescape

from blogwriter import (
    brand,
    claimcheck,
    costs,
    db,
    factcheck,
    images,
    jobs,
    outline,
    pipeline,
    publisher,
    review,
    scorecard,
    writer,
)
from blogwriter import brief as briefs
from blogwriter import trace as traces
from blogwriter.config import Settings, get_settings

PORT = 8095
REFRESH_S = 5  # a page whose post a worker is on reloads this often
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self';"
        " frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
# What the page says after an action (?done=...): fixed text, nothing from the request.
DONE = {
    "new": "Queued: the worker researches it next.",
    "outline": "Outline approved: the writer goes next.",
    "replan": "Sent back to the planner with your note: the outline comes back for approval.",
    "picked": "Picked.",
    "edit": "Your edit is saved. The checkers read what you changed, the scorecard is made"
    " again, and the post waits for your approval again.",
    "approved": "Approved: the worker saves it as a draft on the brand's WordPress.",
    "retry": "Queued again at the stage it failed.",
}
VERDICT_CLASS = {
    "supported": "ok",
    "partly": "partly",
    "unsupported": "no",
    "unchecked": "unchecked",
    "gap": "gap",
    "not_a_fact": "",
}


def create_app(settings: Settings | None = None, *, hosts: set[str] | None = None) -> FastAPI:
    """The app. HOSTS: the names it answers to (Host headers); default: this machine's, on
    PORT."""
    settings = settings or get_settings()
    allowed = hosts or local_hosts(PORT)
    app = FastAPI(title="blogwriter review", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(packages=[("blogwriter", "static")]), name="static")
    pages = Environment(
        loader=PackageLoader("blogwriter", "templates"),
        autoescape=select_autoescape(default=True),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    pages.filters["url"] = safe_url
    pages.filters["host"] = writer.host
    pages.filters["took"] = traces.took
    pages.globals |= {
        "labels": jobs.LABELS,
        "stages": jobs.STAGES,
        "gates": jobs.GATES,
        "seo": scorecard.SEO_CHECKS,
        "verdicts": factcheck.LABELS,
        "effort_target": review.EFFORT_TARGET,
        "faq_heading": writer.FAQ_HEADING,
    }

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        host = request.headers.get("host", "")
        if host not in allowed:
            return PlainTextResponse(f"this server doesn't answer to {host!r}", 421)
        if request.method not in ("GET", "HEAD") and not same_site(request, host):
            return PlainTextResponse("refused: the request came from another site", 403)
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    async def connection() -> AsyncIterator[psycopg.AsyncConnection]:
        async with await db.connect(settings.database_url) as conn:
            yield conn

    Conn = Annotated[psycopg.AsyncConnection, Depends(connection)]

    def page(name: str, status: int = 200, **values: Any) -> HTMLResponse:
        return HTMLResponse(pages.get_template(name).render(**values), status_code=status)

    def redirect(post_id: int, what: str, anchor: str = "") -> RedirectResponse:
        return RedirectResponse(f"/posts/{post_id}?done={what}{anchor}", status_code=303)

    async def again(
        conn: psycopg.AsyncConnection, post_id: int, error: ValueError, **form: Any
    ) -> HTMLResponse:
        """The post's page once more, with what was wrong and what the person typed."""
        shown = await view(conn, post_id, settings)
        if shown is None:
            return page("missing.html", 404, post_id=post_id)
        errors = error.errors if isinstance(error, review.Invalid) else [str(error)]
        fixes = error.fixes if isinstance(error, review.MustFix) else []
        return page("post.html", 400, v=shown, errors=errors, fixes=fixes, form=form)

    async def listing(
        conn: psycopg.AsyncConnection, *, evals: bool = False, status: int = 200, **values: Any
    ) -> HTMLResponse:
        posts = await jobs.list_all(conn, evals=evals)
        return page(
            "index.html",
            status,
            posts=sorted(posts, key=lambda p: p.updated_at, reverse=True),
            brands=[b for b in await brand.list_all(conn) if b[2] is not None],
            evals=evals,
            status_of=jobs.status,
            **values,
        )

    @app.get("/", response_class=HTMLResponse)
    async def index(conn: Conn, evals: bool = False) -> HTMLResponse:
        return await listing(conn, evals=evals)

    @app.post("/posts")
    async def new(
        conn: Conn,
        brand_slug: Annotated[str, Form(alias="brand")],
        topic: Annotated[str, Form()],
        language: Annotated[str, Form()] = "en",
        words: Annotated[int, Form()] = 1500,
        audience: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            if language not in ("en", "hinglish"):
                raise ValueError("the language is en or hinglish")
            if not 300 <= words <= 4000:
                raise ValueError("the length is 300 to 4,000 words")
            if not topic.strip():
                raise ValueError("the topic is empty")
            post_id = await jobs.create(
                conn, brand=brand_slug, topic=" ".join(topic.split()), language=language,
                target_words=words, audience=" ".join(audience.split()) or None,
            )  # fmt: skip
        except ValueError as e:
            form = {"brand": brand_slug, "topic": topic, "language": language, "words": words,
                    "audience": audience}  # fmt: skip
            return await listing(conn, status=400, error=str(e), form=form)
        return redirect(post_id, "new")

    @app.get("/posts/{post_id}", response_class=HTMLResponse)
    async def post_page(
        conn: Conn, post_id: int, what: Annotated[str, Query(alias="done")] = ""
    ) -> HTMLResponse:
        shown = await view(conn, post_id, settings)
        if shown is None:
            return page("missing.html", 404, post_id=post_id)
        return page("post.html", v=shown, message=DONE.get(what), errors=[], fixes=[], form={})

    @app.post("/posts/{post_id}/outline")
    async def approve_outline(
        conn: Conn, post_id: int, edited: Annotated[str, Form(alias="yaml")] = ""
    ) -> Response:
        try:
            made = outline.from_yaml(edited) if edited.strip() else None
            await outline.approve(conn, post_id, made)
        except ValueError as e:
            return await again(conn, post_id, e, yaml=edited)
        return redirect(post_id, "outline")

    @app.post("/posts/{post_id}/replan")
    async def replan(conn: Conn, post_id: int, note: Annotated[str, Form()] = "") -> Response:
        try:
            await outline.replan(conn, post_id, note)
        except ValueError as e:
            return await again(conn, post_id, e, note=note)
        return redirect(post_id, "replan")

    @app.post("/posts/{post_id}/pick")
    async def pick(
        conn: Conn, post_id: int, picture: Annotated[str, Form()], option: Annotated[int, Form()]
    ) -> Response:
        try:
            made = (await pipeline.drafted(conn, post_id)).pictures
            if made is None:
                raise ValueError("this post has no pictures")
            await images.pick(conn, post_id, made, picture, option)
        except ValueError as e:
            return await again(conn, post_id, e)
        return redirect(post_id, "picked", f"#picture-{picture}")

    @app.post("/posts/{post_id}/edit")
    async def edit(conn: Conn, post_id: int, request: Request) -> Response:
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        try:
            await review.revise(conn, post_id, form)
        except ValueError as e:
            return await again(conn, post_id, e, **form)
        return redirect(post_id, "edit")

    @app.post("/posts/{post_id}/approve")
    async def approve_final(
        conn: Conn, post_id: int, anyway: Annotated[str, Form()] = ""
    ) -> Response:
        try:
            await review.approve_final(conn, post_id, anyway=anyway == "yes")
        except ValueError as e:
            return await again(conn, post_id, e)
        return redirect(post_id, "approved")

    @app.post("/posts/{post_id}/retry")
    async def retry(conn: Conn, post_id: int) -> Response:
        try:
            await jobs.retry(conn, post_id)
        except ValueError as e:
            return await again(conn, post_id, e)
        return redirect(post_id, "retry")

    @app.get("/posts/{post_id}/images/{image_id}")
    async def image(conn: Conn, post_id: int, image_id: int) -> Response:
        cur = await conn.execute(
            "SELECT bytes FROM images WHERE image_id = %s AND post_id = %s", (image_id, post_id)
        )
        row = await cur.fetchone()
        if row is None:
            return PlainTextResponse("no such image", 404)
        return Response(
            bytes(row[0]),
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400, immutable"},
        )

    return app


def local_hosts(port: int) -> set[str]:
    names = {"127.0.0.1", "localhost", "[::1]"}
    return {f"{n}:{port}" for n in names} | (names if port == 80 else set())


def same_site(request: Request, host: str) -> bool:
    """A request from this server's own pages: its Origin is this server, or it has none and
    the browser says it's same-origin or typed (curl and tests send neither)."""
    origin = request.headers.get("origin")
    if origin is not None:
        return origin == f"{request.url.scheme}://{host}"
    return request.headers.get("sec-fetch-site", "same-origin") in ("same-origin", "none")


def safe_url(url: str | None) -> str:
    """URL as a link's target if it's http(s); else "#" (a javascript: link can't be one)."""
    if url and urlsplit(url).scheme in ("http", "https"):
        return url
    return "#"


# What a post's page shows


@dataclass
class Sentence:
    n: int
    text: str
    css: str  # its verdict's class, and "risky"
    check: factcheck.Check | None = None
    risky: claimcheck.Flagged | None = None

    @property
    def problem(self) -> bool:
        return self.risky is not None or (self.check is not None and self.check.failing)


@dataclass
class Block:
    is_list: bool
    sentences: list[Sentence]


@dataclass
class PartView:
    part: writer.Written
    label: str
    blocks: list[Block]
    picture: images.Picture | None = None

    @property
    def notable(self) -> list[Sentence]:
        """The sentences to show beside the text: facts, and anything a checker flagged."""
        return [
            s for s in (s for b in self.blocks for s in b.sentences)
            if s.problem or (s.check is not None and s.check.fact)
        ]  # fmt: skip


@dataclass
class View:
    post: jobs.Post
    status: str
    busy: bool  # a worker is on it, or will be: the page reloads itself
    runs: dict[str, tuple[Any, Any]]  # stage -> (started, finished)
    brief: briefs.Brief | None = None
    facts: dict[str, briefs.Fact] = field(default_factory=dict)
    sources: dict[str, briefs.Source] = field(default_factory=dict)
    plan: outline.Outline | None = None  # the outline
    plan_state: str = ""
    plan_yaml: str = ""  # to edit
    notes: list[str] = field(default_factory=list)  # the person's notes to the planner
    checked: pipeline.Checked | None = None
    parts: list[PartView] = field(default_factory=list)
    pictures: images.Pictures | None = None
    card: scorecard.Scorecard | None = None
    revisions: list[review.Revision] = field(default_factory=list)
    effort: review.Effort | None = None
    approval: dict | None = None
    published: publisher.Published | None = None
    markdown: str = ""  # the post as it would be published
    trace: traces.Trace | None = None  # its attempts, calls, time and cost
    spend: costs.Spend | None = None
    rupees: str = ""  # its cost so far, in rupees
    cap_rupees: str = ""

    @property
    def can(self) -> str:
        """What the person can do now: "outline" (approve, edit, send back), "final" (pick,
        edit, approve), or nothing."""
        p = self.post
        if p.state != "waiting":
            return ""
        return "outline" if p.stage == "approve_outline" else "final"

    @property
    def progress(self) -> list[tuple[str, str]]:
        """Each stage's label, and whether it's done, now, or to come."""
        at = jobs.STAGES.index(self.post.stage)
        over = self.post.state == "done"
        return [
            (jobs.LABELS[s], "done" if i < at or over else "now" if i == at else "")
            for i, s in enumerate(jobs.STAGES)
        ]

    @property
    def rechecking(self) -> bool:
        """Sent back by the person's edit, and not yet waiting again."""
        return bool(self.revisions) and self.post.stage in ("draft", "score") and self.busy


async def view(
    conn: psycopg.AsyncConnection, post_id: int, settings: Settings | None = None
) -> View | None:
    """The post's page; with SETTINGS, its cost against its caps too."""
    post = await jobs.get(conn, post_id)
    if post is None:
        return None
    cur = await conn.execute(
        "SELECT stage, started_at, finished_at FROM stage_runs WHERE post_id = %s", (post_id,)
    )
    runs = {stage: (started, finished) for stage, started, finished in await cur.fetchall()}
    v = View(
        post=post,
        status=jobs.status(post),
        busy=post.state in ("queued", "running"),
        runs=runs,
    )
    if (made := await outline.output(conn, post_id, "research")) is not None:
        v.brief = briefs.Brief.model_validate(made)
        v.facts = {f.id: f for f in v.brief.facts}
        v.sources = {s.id: s for s in v.brief.sources}
    with contextlib.suppress(ValueError):
        v.plan, v.plan_state = await outline.current(conn, post_id)
        v.notes = await outline.notes_for(conn, post_id)
        if v.brief is not None and post.stage == "approve_outline":
            v.plan_yaml = outline.to_yaml(v.plan, post_id, v.brief)
    if (made := await outline.output(conn, post_id, "draft", last=True)) is not None:
        v.checked = pipeline.Checked.model_validate(made)
        if v.checked.pictures is not None:
            v.pictures = await images.picked(conn, post_id, v.checked.pictures)
        v.parts = parts(v.checked, v.pictures)
        v.markdown = v.checked.draft.markdown
        if v.pictures is not None:
            v.markdown = images.place(v.markdown, v.pictures)
        v.revisions = await review.revisions(conn, post_id)
        v.effort = await review.effort_of(conn, post_id, v.checked.draft)
    if (made := await outline.output(conn, post_id, "score", last=True)) is not None:
        v.card = scorecard.Scorecard.model_validate(made)
        v.markdown = scorecard.with_related(v.markdown, v.card.related, v.card.language)
    v.approval = await outline.output(conn, post_id, "approve_final")
    if post.stage == "publish" and post.state == "done":
        v.published = await pipeline.published(conn, post_id)
    v.trace = await traces.of(conn, post_id)
    if settings is not None:
        v.spend = await costs.spent(conn, post_id, settings)
        v.rupees = costs.rupees(v.spend.post_usd, settings)
        v.cap_rupees = costs.rupees(v.spend.post_cap, settings)
    return v


def parts(checked: pipeline.Checked, pictures: images.Pictures | None) -> list[PartView]:
    """Each part's paragraphs, sentence by sentence, each with its fact check and claim check
    (numbered as the checkers numbered them), and the picture after it."""
    checks = {(c.part, c.n): c for c in checked.fact_check.checks}
    inline = iter(pictures.inline) if pictures is not None else iter(())
    out = []
    for p in checked.draft.parts:
        blocks, n = [], 0
        for is_list, found in writer.blocks(p.text):
            sentences = []
            for text, _, _ in found:
                n += 1
                check = checks.get((p.key, n))
                risky = checked.claim_check.flagged(p.key, n)
                css = [VERDICT_CLASS[check.verdict]] if check is not None else []
                css += ["risky"] if risky is not None else []
                sentences.append(Sentence(n, text, " ".join(c for c in css if c), check, risky))
            blocks.append(Block(is_list, sentences))
        out.append(PartView(p, writer.label(p), blocks, next(inline, None) if p.picture else None))
    return out
