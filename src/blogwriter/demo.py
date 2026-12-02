"""The demo (the spec: "a 2-minute demo from topic to WordPress draft"): one post driven from its
topic to a draft on the brand's WordPress, a line for each stage as it finishes, and the person
approving on the review page in between, as they would for real.

    blogwriter serve                       # the review page, in one window
    blogwriter demo --brand nisargsattva --topic "Sattu for summer: benefits and 5 recipes"

It runs that post's stages and no other post's (the worker's ONLY), so a queue of other posts
doesn't hold it up. At each approval it prints the post's page and waits for the person: approve,
edit, or send it back there, and it carries on from wherever the post went. It never approves
for them. At the end: the WordPress draft's preview link, the machine time against the spec's 10
minutes, the time spent waiting for the person, and the cost against the cap. With --out, the
same lines go to a Markdown file as they're printed, so a stopped run keeps what it showed.

On this laptop's CPU, llama3.2 takes about an hour of machine time for a post; the spec's 2
minutes is a recording, cut, of a run on a hosted model (docs/demo.md has the shot list)."""

import asyncio
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

import psycopg

from blogwriter import brief as briefs
from blogwriter import costs, jobs, outline, pipeline, trace, worker
from blogwriter.config import Settings

POLL_S = 2.0  # how often it looks whether the person has acted


async def drive(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    post_id: int,
    *,
    page: str,
    runners: Mapping[jobs.Stage, jobs.Runner] | None = None,
    say: Callable[[str], None] = print,
    out: Path | None = None,
) -> jobs.Post:
    """Runs POST_ID until it's drafted in WordPress, fails or is cancelled, waiting for the
    person at each approval; PAGE: the review page's address. Returns the post as it ended."""
    lines: list[str] = []

    def tell(line: str) -> None:
        say(line)
        if out is not None:
            lines.append(line)
            out.write_text("\n".join(lines) + "\n")

    post = await _get(conn, post_id)
    tell(f'# Demo: post {post_id}, "{post.topic}"')
    tell("")
    tell(f"- {_now()} queued: {post.brand}, {post.language}, {post.target_words} words")
    done: set[str] = set()
    while True:
        await worker.run(settings, runners or pipeline.RUNNERS, drain=True, only=post_id)
        post = await _get(conn, post_id)
        for stage in await _finished(conn, post_id):
            if stage not in done:
                done.add(stage)
                tell(f"- {_now()} {await describe(conn, post_id, stage)}")
        if post.state in ("done", "failed", "cancelled"):
            break
        if post.state == "waiting":
            tell(f"- {_now()} {jobs.LABELS[post.stage]}: your turn, at {page}/posts/{post_id}")
            post = await _until_moved(conn, post)
            # A person who sent it back makes earlier stages run again: say so once more.
            done = {s for s in done if s in await _finished(conn, post_id)}
            continue
        await asyncio.sleep(POLL_S)  # in a retry's back-off: queued, not yet runnable
    t = await trace.of(conn, post_id)
    spend = await costs.spent(conn, post_id, settings)
    if post.state == "failed":
        tell(f"- {_now()} failed at {jobs.LABELS[post.stage]}: {post.error}")
    tell("")
    tell(
        f"Machine time {trace.took(t.machine_s)} (the spec: under 10 minutes), waiting for the"
        f" person {trace.took(t.waited_s)}, cost ${spend.post_usd:.4f}"
        f" ({costs.rupees(spend.post_usd, settings)}) of the ${spend.post_cap:.2f} cap,"
        f" {sum(s.calls for s in t.stages)} model calls."
    )
    return post


async def describe(conn: psycopg.AsyncConnection, post_id: int, stage: str) -> str:
    """One line on what a finished stage made."""
    label = jobs.LABELS[stage]  # type: ignore[index]
    took = await _took(conn, post_id, stage)
    made = await outline.output(conn, post_id, stage)
    if stage == "research":
        b = briefs.Brief.model_validate(made)
        tier1 = sum(s.tier == 1 for s in b.sources)
        what = (
            f"{len(b.sources)} sources ({tier1} government, research or institute),"
            f' {len(b.facts)} facts quoted, main keyword "{b.main_keyword}"'
        )
    elif stage == "outline":
        o = outline.Outline.model_validate(made)
        what = f'"{o.title}": {len(o.sections)} sections, {len(o.faq)} questions in the FAQ'
    elif stage == "draft":
        c = pipeline.Checked.model_validate(made)
        support = c.fact_check.support
        what = (
            f"{c.draft.words} of {c.draft.target} words,"
            f" {f'{support:.0%}' if support is not None else '-'} of factual sentences"
            f" supported, {len(c.rounds) - 1} rounds of rewrites, {len(c.problems)} sentences"
            " left for the person"
        )
    elif stage == "score":
        card = await pipeline.scored(conn, post_id)
        voice = f"{card.voice.score}/5" if card.voice.score is not None else "unscored"
        what = (
            f"SEO {sum(c.passed for c in card.checks)}/{len(card.checks)}, voice {voice},"
            f" claim safety {'pass' if card.claim_safety.passed else 'FAIL'},"
            f" {len(card.must)} fixes before publishing"
        )
    elif stage == "publish":
        p = await pipeline.published(conn, post_id)
        what = f"a draft in WordPress: {p.preview}"
    elif stage in jobs.GATES:
        by = (made or {}).get("by", "the person")
        past = " past the fixes it listed" if (made or {}).get("anyway") else ""
        what = f"approved by {by}{past}"
    else:
        what = "done"
    return f"{label} ({took}): {what}"


async def _took(conn: psycopg.AsyncConnection, post_id: int, stage: str) -> str:
    t = await trace.of(conn, post_id)
    s = next((s for s in t.stages if s.stage == stage), None)
    if s is None:
        return "-"
    if stage in jobs.GATES:
        return f"{trace.took(s.seconds)} with the person"
    return f"{trace.took(s.seconds)}, {s.calls} model calls"


async def _finished(conn: psycopg.AsyncConnection, post_id: int) -> list[str]:
    cur = await conn.execute(
        "SELECT stage FROM stage_runs WHERE post_id = %s AND finished_at IS NOT NULL"
        " ORDER BY finished_at",
        (post_id,),
    )
    return [stage for (stage,) in await cur.fetchall()]


async def _until_moved(conn: psycopg.AsyncConnection, post: jobs.Post) -> jobs.Post:
    """Waits while the post waits for the person."""
    while True:
        now = await _get(conn, post.post_id)
        if (now.stage, now.state) != (post.stage, post.state):
            return now
        await asyncio.sleep(POLL_S)


async def _get(conn: psycopg.AsyncConnection, post_id: int) -> jobs.Post:
    post = await jobs.get(conn, post_id)
    if post is None:
        raise ValueError(f"no post {post_id}")
    return post


def _now() -> str:
    return datetime.now().astimezone().strftime("%H:%M:%S")
