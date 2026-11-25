"""blogwriter: the project's commands.

blogwriter migrate      create or update the database schema
blogwriter check        check Postgres, the gateway, and the model each agent gets
blogwriter brand add    add a brand (its profile comes with brand setup)
blogwriter brand list   list the brands
blogwriter post new     queue a post: a topic, a language, a length
blogwriter post list    the posts and their status
blogwriter post show    one post: its stages, steps and model calls
blogwriter approve      approve the outline, or the final post, that a post waits at
blogwriter retry        queue a failed post again, at the stage it failed
blogwriter cancel       stop a post
blogwriter worker       run the stages that are built (--drain: stop once nothing is runnable)
"""

import argparse
import asyncio
import logging
import sys
import time
from datetime import datetime

import openai
import psycopg

from blogwriter import brand, db, gateway, jobs, pipeline, worker
from blogwriter.config import ROLES, Settings, get_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="blogwriter")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="create or update the database schema")
    commands.add_parser("check", help="check Postgres, the gateway and each agent's model")

    brands = commands.add_parser("brand", help="add or list brands")
    actions = brands.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="add a brand")
    add.add_argument("slug", help="a short id: lowercase letters, digits, dashes")
    add.add_argument("name")
    actions.add_parser("list", help="list the brands")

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
    ok = ok and all(answered.values())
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


def _report(name: str, ok: bool, detail: str) -> bool:
    print(f"{'ok' if ok else 'FAIL':<4} {name}: {detail}")
    return ok


async def _brand(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        if args.action == "add":
            await brand.add(conn, args.slug, args.name)
            print(f"added {args.slug}")
            return 0
        for slug, name, posts in await brand.list_all(conn):
            print(f"{slug:<20} {name:<30} {posts} posts")
    return 0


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
        else:
            await _show(conn, args.post_id)
    return 0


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
    if not pipeline.RUNNERS:
        print("no stage is built yet (research comes with Topic 4), so there's nothing to run")
        return 0
    stages = ", ".join(pipeline.RUNNERS)
    print(f"running {stages}; Ctrl-C hands running posts back")
    await worker.run(settings, pipeline.RUNNERS, concurrency=args.concurrency, drain=args.drain)
    return 0
