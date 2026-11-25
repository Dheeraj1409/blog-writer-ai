"""blogwriter: the project's commands.

blogwriter migrate      create or update the database schema
blogwriter check        check Postgres, the gateway, and the model each agent gets
blogwriter brand setup  check a brand's folder, draft its voice.yaml, save its profile
blogwriter brand show   a brand's profile: voice, measures, claims, defaults, image style
blogwriter brand wordpress  store a brand's WordPress login (the password encrypted)
blogwriter brand list   list the brands
blogwriter secret-key   make a key for SECRET_KEYS, which encrypts secrets at rest
blogwriter web search   search the web as the research agent does: what it sees, with tiers
blogwriter web read     read a page as the research agent does: the text kept, tier, flags
blogwriter post new     queue a post: a topic, a language, a length
blogwriter post list    the posts and their status
blogwriter post show    one post: its stages, steps and model calls
blogwriter post brief   a post's research brief: keywords, questions, top articles, facts
blogwriter approve      approve the outline, or the final post, that a post waits at
blogwriter retry        queue a failed post again, at the stage it failed
blogwriter cancel       stop a post
blogwriter worker       run the stages that are built (--drain: stop once nothing is runnable)
"""

import argparse
import asyncio
import getpass
import logging
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path

import httpx2 as httpx
import openai
import psycopg

from blogwriter import brand, crypto, db, gateway, jobs, pipeline, search, web, worker
from blogwriter import brief as briefs
from blogwriter.config import ROLES, Settings, get_settings
from blogwriter.crypto import Keys


def main() -> None:
    parser = argparse.ArgumentParser(prog="blogwriter")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="create or update the database schema")
    commands.add_parser("check", help="check Postgres, the gateway and each agent's model")

    brands = commands.add_parser("brand", help="set up, show or list brands")
    actions = brands.add_subparsers(dest="action", required=True)
    setup = actions.add_parser("setup", help="check a brand folder and save its profile")
    setup.add_argument("folder", type=Path, help="e.g. brands/nisargsattva")
    setup.add_argument(
        "--redraft-voice", action="store_true", help="draft voice.yaml again from the samples"
    )
    show_brand = actions.add_parser("show", help="a brand's profile")
    show_brand.add_argument("slug")
    show_brand.add_argument("--version", type=int, help="default: the latest")
    wordpress = actions.add_parser(
        "wordpress",
        help="store the WordPress login; the application password is read from"
        " WP_APP_PASSWORD or asked for",
    )
    wordpress.add_argument("slug")
    wordpress.add_argument("--url", required=True, help="the site, e.g. https://example.com")
    wordpress.add_argument("--user", required=True, help="the WordPress user name")
    actions.add_parser("list", help="list the brands")
    key = commands.add_parser("secret-key", help="make a key for SECRET_KEYS")
    key.add_argument("--id", default=f"k{date.today():%Y%m%d}", help="default: k<today>")

    webs = commands.add_parser("web", help="try the research agent's web tools")
    actions = webs.add_subparsers(dest="action", required=True)
    find = actions.add_parser("search", help="what the research agent sees for a query")
    find.add_argument("query")
    find.add_argument("--all", action="store_true", help="every result, in the provider's order")
    read = actions.add_parser("read", help="what the research agent keeps from a page")
    read.add_argument("url")
    read.add_argument("--chars", type=int, default=1200, help="text to print (default 1200)")

    posts = commands.add_parser("post", help="queue, list or show posts")
    actions = posts.add_subparsers(dest="action", required=True)
    new = actions.add_parser("new", help="queue a post")
    new.add_argument("--brand", required=True, help="the brand's slug")
    new.add_argument("--topic", required=True)
    new.add_argument("--lang", choices=["en", "hinglish"], default="en")
    new.add_argument("--words", type=int, default=1500, help="target length (default 1500)")
    new.add_argument("--audience", help="who it's for, if not the brand's usual readers")
    actions.add_parser("list", help="the posts and their status")
    show = actions.add_parser("show", help="one post's stages, steps and model calls")
    show.add_argument("post_id", type=int)
    shown = actions.add_parser("brief", help="a post's research brief, its quotes checked")
    shown.add_argument("post_id", type=int)
    shown.add_argument("--json", action="store_true", help="the brief as JSON")

    for name, text in [
        ("approve", "approve the outline, or final post, a post waits at"),
        ("retry", "queue a failed post again, at the stage it failed"),
        ("cancel", "stop a post"),
    ]:
        commands.add_parser(name, help=text).add_argument("post_id", type=int)

    work = commands.add_parser("worker", help="run the stages that are built")
    work.add_argument("--concurrency", type=int, default=1, help="posts at once (default 1)")
    work.add_argument("--drain", action="store_true", help="stop once nothing is runnable")

    args = parser.parse_args()
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("blogwriter").setLevel(logging.INFO)
    run = {
        "migrate": _migrate,
        "check": _check,
        "brand": _brand,
        "secret-key": _secret_key,
        "web": _web,
        "post": _post,
        "approve": _approve,
        "retry": _retry,
        "cancel": _cancel,
        "worker": _worker,
    }[args.command]
    try:
        sys.exit(asyncio.run(run(get_settings(), args)))
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


async def _migrate(settings: Settings, args: argparse.Namespace) -> int:
    applied = await db.migrate(settings.database_url)
    print("applied " + ", ".join(applied) if applied else "up to date")
    return 0


async def _check(settings: Settings, args: argparse.Namespace) -> int:
    ok = await _check_postgres(settings)
    client = gateway.make_client(settings, max_retries=0)
    answered: dict[str, str | None] = {}  # model asked for -> the model that answered
    for requested in dict.fromkeys(settings.model_for(role) for role in ROLES):
        answered[requested] = await _check_chat(client, requested)
    ok = await _check_search(settings) and ok and all(answered.values())
    for role in ROLES:
        requested = settings.model_for(role)
        print(f"     {role:<9} {requested} -> {answered[requested] or 'failed'}")
    writer = answered[settings.writer_model]
    graders = [r for r in ("checker", "judge") if answered[settings.model_for(r)] == writer]
    if writer and graders:
        print(
            f"warn the {' and the '.join(graders)} run on the writer's model ({writer}): fine"
            " for wiring, but they'd be grading their own model's work"
        )
    return 0 if ok else 1


async def _check_postgres(settings: Settings) -> bool:
    try:
        async with await db.connect(settings.database_url) as conn:
            todo = await db.pending(conn)
    except psycopg.OperationalError as e:
        return _report("postgres", False, str(e).strip())
    if todo:
        return _report("postgres", False, f"{len(todo)} migrations pending: `blogwriter migrate`")
    return _report("postgres", True, "schema up to date")


async def _check_chat(client: openai.AsyncOpenAI, model: str) -> str | None:
    """The model that answered for MODEL (a tier resolves to one), or None if the call failed."""
    call = gateway.Call(role="check", prompt="check", version="1", user_id="check")
    start = time.perf_counter()
    try:
        reply = await gateway.chat(
            None,
            client,
            [{"role": "user", "content": "Reply with the single word: ok"}],
            call,
            model=model,
            cache="off",
            max_tokens=5,
        )
    except openai.OpenAIError as e:
        _report(f"chat {model}", False, str(e))
        return None
    text = (reply.choices[0].message.content or "").strip()
    seconds = time.perf_counter() - start
    _report(f"chat {model}", True, f"-> {reply.model}, {seconds:.2f} s: {text!r}")
    return reply.model


async def _check_search(settings: Settings) -> bool:
    name = f"search {settings.search_provider}"
    start = time.perf_counter()
    try:
        async with search.make_client() as client:
            hits = await search.search(client, settings, "sattu nutrition")
    except (httpx.HTTPError, search.SearchFailed, ValueError) as e:
        return _report(name, False, str(e) or type(e).__name__)
    seconds = time.perf_counter() - start
    return _report(name, bool(hits), f"{len(hits)} results in {seconds:.1f} s")


def _report(name: str, ok: bool, detail: str) -> bool:
    print(f"{'ok' if ok else 'FAIL':<4} {name}: {detail}")
    return ok


async def _brand(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        match args.action:
            case "setup":
                client = gateway.make_client(settings)
                done = await brand.setup(
                    conn, client, settings, args.folder, redraft_voice=args.redraft_voice
                )
                _print_setup(done, args.folder)
            case "show":
                version, profile = await brand.get(conn, args.slug, args.version)
                _print_profile(version, profile)
            case "wordpress":
                if settings.secret_keys is None:
                    raise ValueError("set SECRET_KEYS in .env first (`blogwriter secret-key`)")
                keys = Keys(settings.secret_keys.get_secret_value())
                password = os.environ.get("WP_APP_PASSWORD") or getpass.getpass(
                    "application password: "
                )
                await brand.set_wordpress(conn, keys, args.slug, args.url, args.user, password)
                print(f"stored {args.slug}'s WordPress login, encrypted with key {keys.current}")
            case _:
                for slug, name, version, posts, wp in await brand.list_all(conn):
                    profile = f"profile v{version}" if version else "no profile"
                    login = "WordPress login stored" if wp else "no WordPress login"
                    print(f"{slug:<20} {name:<24} {profile:<12} {posts:>4} posts  {login}")
    return 0


def _print_setup(done: brand.Setup, folder: Path) -> None:
    state = "saved" if done.added else "unchanged"
    print(f"{done.slug}: profile version {done.version} {state}")
    if done.drafted:
        print(f"     drafted {folder / 'voice.yaml'}: read it, correct it, set reviewed: true")
    if done.dropped:
        print(f"     dropped from the draft, not in the samples: {', '.join(done.dropped)}")
    for warning in done.warnings:
        print(f"warn {warning}")


def _print_profile(version: int, p: brand.Profile) -> None:
    v, s = p.voice, p.style
    print(
        f"{p.name} ({p.slug}), profile version {version}{' (placeholder)' if p.placeholder else ''}"
    )
    print(f"site:      {p.site}")
    print(f"audience:  {p.audience}")
    for product in p.products:
        print(f"product:   {product.name} ({product.id})")
    print(f"\nvoice:     {v.summary}")
    print(f"tone:      {', '.join(v.tone)}")
    print(f"reader:    {v.reader}")
    print(f"drafted by {v.drafted_by}, {'reviewed' if v.reviewed else 'not reviewed'}")
    grade = "n/a" if s.reading_grade is None else f"{s.reading_grade:.1f}"
    print(
        f"measured:  reading grade {grade}, {s.sentence_words} words a sentence,"
        f" {s.paragraph_sentences} sentences a paragraph, 'you' {s.you_per_100_words} per 100"
        f" words, {s.exclamations_per_100_sentences}% of sentences end in !"
    )
    placeholders = sum(x.placeholder for x in p.samples)
    print(f"samples:   {len(p.samples)} ({placeholders} placeholders), {s.words} words")
    print(f"\nuse:       {', '.join(p.words.use) or '-'}")
    print(f"avoid:     {', '.join(p.words.avoid)}")
    print("\nclaims:")
    for c in p.claims:
        notes = f"  ({'; '.join(c.notes)})" if c.notes else ""
        print(f"  {c.status:<8} {c.id}: {c.text!r} [{c.kind}]{notes}")
    d, i = p.defaults, p.images
    print(f"\ncategories: {', '.join(d.categories)}; tags: {', '.join(d.tags) or '-'}")
    print(f"call to action: {d.cta.text} -> {d.cta.url}")
    print(f"images:    {', '.join(i.colours)}; {i.mood}; people: {i.people}")
    print(f"           always: {'; '.join(i.rules)}")


async def _secret_key(settings: Settings, args: argparse.Namespace) -> int:
    print(f"SECRET_KEYS={crypto.new_key(args.id)}")
    print("# put it in .env; to rotate, put a new key first and keep the old one after a comma")
    return 0


async def _web(settings: Settings, args: argparse.Namespace) -> int:
    if args.action == "search":
        async with search.make_client() as client:
            hits = await search.search(client, settings, args.query)
        shown = hits if args.all else search.ranked(hits, settings.search_results)
        for h in shown:
            tier = "-" if h.tier is None else h.tier
            print(f"{h.rank:>3}  tier {tier}  {h.source:<10} {h.url}")
            print(f"     {h.title[:90]}")
        if not args.all:
            print(
                f"\n{len(shown)} of {len(hits)} results: sources only, by tier (--all: every one)"
            )
        return 0
    async with web.Reader(settings) as reader:
        page = await reader.read(args.url)
    print(f"{page.status}: {page.reason}" if page.reason else page.status)
    print(f"url:       {page.final_url or page.url}")
    print(f"source:    {page.source}, tier {'-' if page.tier is None else page.tier}")
    if page.status == "read":
        pdf = f", {len(page.page_starts)} pages" if page.page_starts else ""
        print(f"format:    {page.format}{pdf}, {page.bytes:,} bytes, {page.words:,} words")
        print(f"title:     {page.title}")
        print(f"site:      {page.site}; published {page.published or 'unknown'}")
    print(f"took:      {page.ms / 1000:.1f} s")
    for flag in page.flags:
        print(f"flag       {flag}")
    if page.text:
        print(f"\n{page.text[: args.chars]}")
    return 0 if page.status == "read" else 1


async def _post(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        if args.action == "new":
            post_id = await jobs.create(
                conn,
                brand=args.brand,
                topic=args.topic,
                language=args.lang,
                target_words=args.words,
                audience=args.audience,
            )
            print(f"queued post {post_id}")
        elif args.action == "list":
            for post in await jobs.list_all(conn):
                print(
                    f"{post.post_id:>4}  {post.brand:<14} {post.language:<8}"
                    f" {jobs.status(post)[:40]:<40} {post.state:<9} {post.topic[:50]}"
                )
        elif args.action == "brief":
            return await _brief(conn, args.post_id, as_json=args.json)
        else:
            await _show(conn, args.post_id)
    return 0


async def _brief(conn: psycopg.AsyncConnection, post_id: int, *, as_json: bool) -> int:
    cur = await conn.execute(
        "SELECT output FROM stage_runs WHERE post_id = %s AND stage = 'research'"
        " AND finished_at IS NOT NULL",
        (post_id,),
    )
    if (row := await cur.fetchone()) is None:
        raise ValueError(f"post {post_id} has no brief yet: its research hasn't finished")
    made = briefs.Brief.model_validate(row[0])
    problems = await briefs.check(conn, made)
    if as_json:
        print(made.model_dump_json(indent=2))
    else:
        _print_brief(post_id, made)
    if problems:
        for problem in problems:
            print(f"FAIL {problem}", file=sys.stderr)
        return 1
    print(f"\nok   all {len(made.facts)} quotes are the saved pages' own text")
    return 0


def _print_brief(post_id: int, b: briefs.Brief) -> None:
    def tier(t: int | None) -> str:
        return "-" if t is None else str(t)

    u = b.usage
    print(f"brief for post {post_id}: {b.topic} ({b.language}, {b.target_words} words)")
    print(f"readers:      {b.audience}")
    print(f"main keyword: {b.main_keyword}   subject: {', '.join(b.subject)}")
    print("keywords:     " + ", ".join(
        k.text + ("" if k.origin == "autocomplete" else " (model)") for k in b.keywords
    ))  # fmt: skip
    print(
        f"research:     {u.searches} searches; {u.pages_read} pages read, {u.pages_failed}"
        f" failed, {u.pages_skipped} skipped"
    )
    print("\nquestions readers ask")
    for q in b.questions:
        answer = ", ".join(q.facts) if q.facts else "no source answers it"
        origin = "" if q.origin == "autocomplete" else " (model)"
        risky = " [disease: no claims]" if q.risky else ""
        print(f"  {q.id:<4} {q.text}{origin}{risky}  -> {answer}")
    print("\ntop articles for the main keyword")
    for c in b.competitors:
        state = "" if c.status == "read" else f"  [{c.status}: {c.reason}]"
        print(f"  {c.rank:>2}. tier {tier(c.tier)}  {c.url}{state}")
        if c.covers:
            print(f"      covers: {'; '.join(c.covers)}")
    left = [q for q in b.gaps.questions] + b.gaps.other
    print(f"  they leave out: {'; '.join(left) or '-'}")
    print("\nsources and facts")
    by_source: dict[str, list[briefs.Fact]] = {}
    for f in b.facts:
        by_source.setdefault(f.source, []).append(f)
    for s in b.sources:
        when = f", {s.published}" if s.published else ""
        print(f"  {s.id:<4} tier {s.tier} {s.source:<10} {s.site or s.url}{when}")
        print(f"       {(s.title or s.url)[:90]}")
        for f in by_source.get(s.id, []):
            answers = f" [{f.question}]" if f.question else ""
            print(f"       {f.id:<4}{answers} {f.point}")
            print(f'            "{f.quote[:160]}{"..." if len(f.quote) > 160 else ""}"')
            print(f"            {f.link}")
    print(f"\nangle: {b.angle or '-'}")
    for note in b.notes:
        print(f"note  {note}")


async def _show(conn: psycopg.AsyncConnection, post_id: int) -> None:
    post = await jobs.get(conn, post_id)
    if post is None:
        raise ValueError(f"no post {post_id}")
    cur = await conn.execute(
        "SELECT r.stage, r.started_at, r.finished_at, count(s.key) FROM stage_runs r"
        " LEFT JOIN steps s USING (post_id, stage) WHERE r.post_id = %s"
        " GROUP BY r.stage, r.started_at, r.finished_at",
        (post_id,),
    )
    runs = sorted(await cur.fetchall(), key=lambda r: jobs.STAGES.index(r[0]))
    cur = await conn.execute(
        "SELECT role, count(*), count(error), sum(input_tokens), sum(output_tokens), sum(ms),"
        " sum(cost_usd) FROM model_calls WHERE post_id = %s GROUP BY role ORDER BY role",
        (post_id,),
    )
    calls = await cur.fetchall()

    print(f"post {post.post_id} · {post.brand} · {post.language} · {post.target_words} words")
    print(f"topic:   {post.topic}")
    attempt = f", attempt {post.attempts}" if post.attempts else ""
    print(f"status:  {jobs.status(post)} ({post.state}{attempt})")
    if post.error:
        print(f"error:   {post.error}")
    if runs:
        print(f"\n{'stage':<16} {'started':<9} {'took':>10} {'steps':>6}")
    for stage, started, finished, steps in runs:
        took = _took(started, finished) if finished else "waiting" if stage in jobs.GATES else ""
        print(f"{stage:<16} {started.astimezone():%H:%M:%S} {took:>10} {steps:>6}")
    if calls:
        print(
            f"\n{'model calls':<12} {'calls':>6} {'failed':>7} {'tokens in':>10} {'out':>8}"
            f" {'seconds':>8} {'cost $':>8}"
        )
    for role, n, failed, tokens_in, tokens_out, ms, cost in calls:
        print(
            f"{role:<12} {n:>6} {failed:>7} {tokens_in or 0:>10} {tokens_out or 0:>8}"
            f" {ms / 1000:>8.1f} {'?' if cost is None else f'{cost:.4f}':>8}"
        )


def _took(started: datetime, finished: datetime) -> str:
    seconds = (finished - started).total_seconds()
    return f"{seconds:.1f} s" if seconds < 60 else f"{seconds // 60:.0f} min {seconds % 60:02.0f} s"


async def _approve(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        gate = await jobs.approve(conn, args.post_id)
    print(f"post {args.post_id}: {gate} approved")
    return 0


async def _retry(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        stage = await jobs.retry(conn, args.post_id)
    print(f"post {args.post_id}: queued again at {stage}")
    return 0


async def _cancel(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        await jobs.cancel(conn, args.post_id)
    print(f"post {args.post_id}: cancelled")
    return 0


async def _worker(settings: Settings, args: argparse.Namespace) -> int:
    stages = ", ".join(pipeline.RUNNERS)
    print(f"running {stages}; Ctrl-C hands running posts back")
    await worker.run(settings, pipeline.RUNNERS, concurrency=args.concurrency, drain=args.drain)
    return 0
