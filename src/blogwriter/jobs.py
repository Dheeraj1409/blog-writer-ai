"""A post's job: the fixed stages it moves through, the lease a worker holds while it runs one,
and the steps saved inside a stage.

Stages are what a person sees (Researching, Ready for review, ...) and where they approve. The
order is fixed in code; models decide things only inside a stage. Steps are the unit of resume:
a stage that runs again calls its steps again in the same order, and a saved one returns its
output instead of running. A crash costs at most the step it was in.

A worker holds a post under a lease, renewed while the stage runs. If the worker stops renewing
(it died), another one takes the post over once the lease runs out. Every write a worker makes
checks its lease token, so one that lost the lease can't write over the new owner's work.

Each lease is an attempt, recorded in `attempts`: the worker, when it started, its last renewal,
how it ended. A dead worker can't record its end; the worker that takes over closes its attempt
as lost, at its last sign of life (a renewal, a saved step, a recorded call). A post's machine
time is the sum of its attempts (trace.py).

Every model call a stage makes is held to the post's and the month's cost caps first
(costs.py): over one, the stage fails at once (OverBudget), with what to do about it."""

import os
import socket
import uuid
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, get_args

import psycopg
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from blogwriter import brand, costs, gateway
from blogwriter.config import Role, Settings

# In order. Keep in step with the CHECK on posts.stage.
Stage = Literal[
    "research", "outline", "approve_outline", "draft", "score", "approve_final", "publish"
]
STAGES: tuple[Stage, ...] = get_args(Stage)
# Approvals: the job waits for a person (`blogwriter approve`); no worker runs them.
GATES: frozenset[Stage] = frozenset({"approve_outline", "approve_final"})
State = Literal["queued", "running", "waiting", "failed", "done", "cancelled"]

# What a person sees at each stage.
LABELS: dict[Stage, str] = {
    "research": "Researching",
    "outline": "Planning",
    "approve_outline": "Outline ready for review",
    "draft": "Writing and checking",
    "score": "Scoring",
    "approve_final": "Ready for review",
    "publish": "Publishing",
}


class LeaseLost(Exception):
    """The post was cancelled, or another worker took it over: stop, and write nothing more."""


class Permanent(Exception):
    """A failure that running the stage again won't fix (over budget, bad input): the post
    fails now instead of retrying."""


class OverBudget(Permanent):
    """The post or the month has spent its cap, or the post's cost can't be known (costs.py)."""


def me() -> str:
    """This worker, as its attempts record it."""
    return f"{socket.gethostname()}:{os.getpid()}"


@dataclass(frozen=True, slots=True)
class Post:
    post_id: int
    brand: str  # the brand's slug
    profile_version: int | None  # the brand profile it's written with (None: a Topic 1 row)
    topic: str
    language: str
    target_words: int
    audience: str | None
    eval_run: int | None  # the eval run it belongs to (evals.py); None: a real post
    stage: Stage
    state: State
    detail: str | None
    attempts: int
    error: str | None
    lease_token: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


_COLUMNS = """p.post_id, b.slug AS brand, p.profile_version, p.topic, p.language,
    p.target_words, p.audience, p.eval_run, p.stage, p.state, p.detail, p.attempts, p.error,
    p.lease_token, p.created_at, p.updated_at"""


def status(post: Post) -> str:
    """The post's status as a person reads it: "Researching: reading page 4"."""
    match post.state:
        case "done":
            return "Drafted"
        case "cancelled":
            return "Cancelled"
        case "failed":
            return f"Failed at {post.stage}"
    label = LABELS[post.stage]
    return f"{label}: {post.detail}" if post.detail else label


async def create(
    conn: psycopg.AsyncConnection,
    *,
    brand: str,
    topic: str,
    language: str,
    target_words: int,
    audience: str | None = None,
    eval_run: int | None = None,
    eval_item: str | None = None,
) -> int:
    """Queues a new post at the first stage, written with the brand's latest profile, and
    returns its id. EVAL_RUN and EVAL_ITEM: an eval run's post for that topic (evals.py)."""
    cur = await conn.execute(
        "SELECT b.brand_id, max(p.version) FROM brands b"
        " LEFT JOIN brand_profiles p USING (brand_id) WHERE b.slug = %s GROUP BY b.brand_id",
        (brand,),
    )
    row = await cur.fetchone()
    if row is None:
        raise ValueError(f"no brand {brand!r}: set it up with `blogwriter brand setup`")
    brand_id, version = row
    if version is None:
        raise ValueError(f"brand {brand!r} has no profile: run `blogwriter brand setup`")
    cur = await conn.execute(
        "INSERT INTO posts (brand_id, profile_version, topic, language, target_words, audience,"
        " eval_run, eval_item) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING post_id",
        (brand_id, version, topic, language, target_words, audience, eval_run, eval_item),
    )
    (post_id,) = await cur.fetchone()  # type: ignore[misc]
    return post_id


async def get(conn: psycopg.AsyncConnection, post_id: int) -> Post | None:
    cur = conn.cursor(row_factory=class_row(Post))
    await cur.execute(
        f"SELECT {_COLUMNS} FROM posts p JOIN brands b USING (brand_id) WHERE p.post_id = %s",
        (post_id,),
    )
    return await cur.fetchone()


async def list_all(conn: psycopg.AsyncConnection, *, evals: bool = False) -> list[Post]:
    """The posts; eval runs' posts too if EVALS."""
    cur = conn.cursor(row_factory=class_row(Post))
    await cur.execute(
        f"SELECT {_COLUMNS} FROM posts p JOIN brands b USING (brand_id)"
        " WHERE %s OR p.eval_run IS NULL ORDER BY p.post_id",
        (evals,),
    )
    return await cur.fetchall()


async def claim(
    conn: psycopg.AsyncConnection,
    stages: Iterable[Stage],
    *,
    lease_s: float,
    max_attempts: int,
    worker: str | None = None,
    only: int | None = None,
) -> Post | None:
    """Takes the oldest post at one of STAGES that is queued (and past its back-off), or whose
    worker's lease ran out, and leases it: a new attempt, by WORKER (default: this process).
    ONLY: that post or none. SKIP LOCKED: workers claiming at once get different posts. A post
    taken over has its dead worker's attempt closed as lost. A post past MAX_ATTEMPTS fails
    instead (crashes count, so a stage that kills its worker every time can't loop forever), and
    the next one is tried."""
    stages = list(stages)
    while True:
        async with conn.transaction():
            cur = conn.cursor(row_factory=class_row(Post))
            await cur.execute(
                f"""
                WITH claimed AS (
                    UPDATE posts SET state = 'running', lease_token = gen_random_uuid(),
                        lease_until = now() + make_interval(secs => %(lease)s),
                        attempts = attempts + 1, updated_at = now()
                    WHERE post_id = (
                        SELECT post_id FROM posts
                        WHERE stage = ANY(%(stages)s)
                          AND (%(only)s::bigint IS NULL OR post_id = %(only)s)
                          AND ((state = 'queued' AND run_after <= now())
                               OR (state = 'running' AND lease_until < now()))
                        ORDER BY post_id LIMIT 1 FOR UPDATE SKIP LOCKED)
                    RETURNING *)
                SELECT {_COLUMNS} FROM claimed p JOIN brands b USING (brand_id)
                """,
                {"lease": lease_s, "stages": stages, "only": only},
            )
            post = await cur.fetchone()
            if post is None:
                return None
            # The post is ours now, so an attempt still open on it is a worker that stopped
            # renewing.
            await _close_dead(
                conn, post.post_id, "its worker stopped renewing the lease (it died, or stalled)"
            )
            if post.attempts <= max_attempts:
                await conn.execute(
                    "INSERT INTO stage_runs (post_id, stage) VALUES (%s, %s)"
                    " ON CONFLICT DO NOTHING",  # its first attempt, or one after a crash
                    (post.post_id, post.stage),
                )
                await conn.execute(
                    "INSERT INTO attempts (lease_token, post_id, stage, n, worker)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    (post.lease_token, post.post_id, post.stage, post.attempts, worker or me()),
                )
                return post
            last = post.error or "the worker stopped without recording an error (a crash?)"
            await conn.execute(
                "UPDATE posts SET state = 'failed', lease_token = NULL, lease_until = NULL,"
                " attempts = %s, error = %s, updated_at = now() WHERE post_id = %s",
                (
                    max_attempts,
                    f"gave up after {max_attempts} attempts; last: {last}",
                    post.post_id,
                ),
            )


async def _close_dead(conn: psycopg.AsyncConnection, post_id: int, error: str) -> None:
    """Closes POST_ID's open attempt as lost, at its worker's last sign of life: its last lease
    renewal, step saved or call recorded, whichever came last (a renewal comes every third of
    the lease; a step can come in between)."""
    await conn.execute(
        """
        UPDATE attempts a SET outcome = 'lost', error = %s, ended_at = greatest(
            a.alive_at,
            (SELECT max(s.finished_at) FROM steps s WHERE s.post_id = a.post_id
               AND s.stage = a.stage AND s.finished_at >= a.started_at),
            (SELECT max(c.created_at) FROM model_calls c WHERE c.post_id = a.post_id
               AND c.stage = a.stage AND c.created_at >= a.started_at))
        WHERE a.post_id = %s AND a.ended_at IS NULL
        """,
        (error, post_id),
    )


async def renew(conn: psycopg.AsyncConnection, post: Post, lease_s: float) -> bool:
    """Extends the lease; False if it's lost (cancelled, or taken over)."""
    cur = await conn.execute(
        "UPDATE posts SET lease_until = now() + make_interval(secs => %s)"
        " WHERE post_id = %s AND lease_token = %s",
        (lease_s, post.post_id, post.lease_token),
    )
    if cur.rowcount == 1:
        await conn.execute(
            "UPDATE attempts SET alive_at = now() WHERE lease_token = %s", (post.lease_token,)
        )
    return cur.rowcount == 1


async def _ended(
    conn: psycopg.AsyncConnection, post: Post, outcome: str, error: str | None = None
) -> None:
    """Closes POST's attempt (its lease token's), unless the worker that took over did."""
    await conn.execute(
        "UPDATE attempts SET ended_at = now(), alive_at = now(), outcome = %s, error = %s"
        " WHERE lease_token = %s AND ended_at IS NULL",
        (outcome, error, post.lease_token),
    )


async def lost(conn: psycopg.AsyncConnection, post: Post) -> None:
    """The worker found its lease gone (the post was cancelled, or another worker took it over
    after a stall): its attempt ends now."""
    await _ended(conn, post, "lost", "the lease was gone: cancelled, or taken over")


# What an eval post's outline approval records: no person looked at it.
EVAL_APPROVAL = {"approved": True, "by": "eval run"}


async def finish(conn: psycopg.AsyncConnection, post: Post, output: Any) -> None:
    """Saves the stage's output (JSON) and moves the post on: to the next stage, to wait for a
    person if that's an approval, or to done after the last. An eval post's outline is approved
    as it is (an eval runs 20 topics after every change; no one approves 20 outlines), so it
    goes on to the draft; it still waits at the final approval, and is never published."""
    i = STAGES.index(post.stage)
    after = STAGES[i + 1] if i + 1 < len(STAGES) else None
    skipped = None
    if after == "approve_outline" and post.eval_run is not None:
        skipped, after = after, STAGES[i + 2]
    state: State = "done" if after is None else "waiting" if after in GATES else "queued"
    async with conn.transaction():
        cur = await conn.execute(
            "UPDATE posts SET stage = %s, state = %s, attempts = 0, detail = NULL, error = NULL,"
            " lease_token = NULL, lease_until = NULL, run_after = now(), updated_at = now()"
            " WHERE post_id = %s AND lease_token = %s",
            (after or post.stage, state, post.post_id, post.lease_token),
        )
        if cur.rowcount == 0:
            raise LeaseLost(post.post_id)
        await _ended(conn, post, "done")
        await conn.execute(
            "UPDATE stage_runs SET finished_at = now(), output = %s"
            " WHERE post_id = %s AND stage = %s",
            (Jsonb(output), post.post_id, post.stage),
        )
        # A stage sent back (rewind) has the next stage's row already: it starts again now.
        await conn.execute(
            "UPDATE stage_runs SET started_at = now()"
            " WHERE post_id = %s AND stage = %s AND finished_at IS NULL",
            (post.post_id, after),
        )
        if after in GATES:  # the wait for the person starts now
            await conn.execute(
                "INSERT INTO stage_runs (post_id, stage) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (post.post_id, after),
            )
        if skipped is not None:
            await conn.execute(
                "INSERT INTO stage_runs (post_id, stage, finished_at, output)"
                " VALUES (%s, %s, now(), %s) ON CONFLICT DO NOTHING",
                (post.post_id, skipped, Jsonb(EVAL_APPROVAL)),
            )


async def fail(
    conn: psycopg.AsyncConnection,
    post: Post,
    error: str,
    *,
    permanent: bool,
    max_attempts: int,
    backoff_s: float,
) -> None:
    """A failed attempt. The stage runs again after a back-off that doubles each attempt; a
    permanent failure, or the last attempt's, fails the post."""
    final = permanent or post.attempts >= max_attempts
    await _ended(conn, post, "failed", error)
    cur = await conn.execute(
        "UPDATE posts SET state = %s, error = %s, lease_token = NULL, lease_until = NULL,"
        " run_after = now() + make_interval(secs => %s), updated_at = now()"
        " WHERE post_id = %s AND lease_token = %s",
        (
            "failed" if final else "queued",
            error,
            0 if final else backoff_s * 2 ** (post.attempts - 1),
            post.post_id,
            post.lease_token,
        ),
    )
    if cur.rowcount == 0:
        raise LeaseLost(post.post_id)


async def release(conn: psycopg.AsyncConnection, post: Post) -> None:
    """Hands the stage back when the worker stops, so another worker takes it at once instead of
    after the lease runs out. The attempt doesn't count."""
    await _ended(conn, post, "released")
    await conn.execute(
        "UPDATE posts SET state = 'queued', attempts = attempts - 1, lease_token = NULL,"
        " lease_until = NULL, updated_at = now() WHERE post_id = %s AND lease_token = %s",
        (post.post_id, post.lease_token),
    )


async def approve(
    conn: psycopg.AsyncConnection, post_id: int, output: Any = None, *, gate: Stage | None = None
) -> Stage:
    """Moves a post waiting at an approval on to the next stage, and returns the approval.
    OUTPUT is what the person approved (outline.approve records an edited outline); None
    records a plain yes. GATE: refuse unless the post waits at that approval. An eval post's
    final approval is refused: eval posts are never published."""
    async with conn.transaction():
        cur = await conn.execute(
            "SELECT stage, eval_run FROM posts WHERE post_id = %s AND state = 'waiting' FOR UPDATE",
            (post_id,),
        )
        row = await cur.fetchone()
        if row is None:
            raise ValueError(f"post {post_id} isn't waiting for an approval")
        if gate is not None and row[0] != gate:
            raise ValueError(f"post {post_id} waits at {row[0]}, not {gate}")
        gate = row[0]
        assert gate is not None
        if gate == "approve_final" and row[1] is not None:
            raise ValueError(f"post {post_id} is an eval run's: it isn't published")
        after = STAGES[STAGES.index(gate) + 1]  # an approval is never the last stage
        await conn.execute(
            "UPDATE posts SET stage = %s, state = 'queued', run_after = now(), updated_at = now()"
            " WHERE post_id = %s",
            (after, post_id),
        )
        await conn.execute(
            "UPDATE stage_runs SET finished_at = now(), output = %s"
            " WHERE post_id = %s AND stage = %s",
            (Jsonb({"approved": True} if output is None else output), post_id, gate),
        )
    return gate


async def retry(conn: psycopg.AsyncConnection, post_id: int) -> Stage:
    """Queues a failed post again at the stage it failed, with its attempts back to zero. Steps
    that stage saved stay saved."""
    cur = await conn.execute(
        "UPDATE posts SET state = 'queued', attempts = 0, run_after = now(), updated_at = now()"
        " WHERE post_id = %s AND state = 'failed' RETURNING stage",
        (post_id,),
    )
    row = await cur.fetchone()
    if row is None:
        raise ValueError(f"post {post_id} hasn't failed")
    return row[0]


async def again(conn: psycopg.AsyncConnection, post_id: int) -> None:
    """Queues a published (or failed) post's publish stage again. It finds what the earlier run
    made on the site and makes only what's missing (publisher.py): never a second post."""
    cur = await conn.execute(
        "UPDATE posts SET state = 'queued', attempts = 0, error = NULL, run_after = now(),"
        " updated_at = now() WHERE post_id = %s AND stage = 'publish'"
        " AND state IN ('done', 'failed')",
        (post_id,),
    )
    if cur.rowcount == 0:
        raise ValueError(f"post {post_id} isn't published or failed at publishing")


async def rewind(conn: psycopg.AsyncConnection, post_id: int, to: Stage, *, gate: Stage) -> None:
    """Sends a post waiting at GATE back to TO, an earlier stage, to run again: the person asked
    for it at the approval (review.py: the outline planned again with a note, the draft checked
    again after an edit). TO and every stage after it are unfinished again, but keep their last
    output, which TO reads as its base (StageContext.last) and the page shows meanwhile. Their
    saved steps stay, so the run pays only for what changed: the checkers' steps are keyed by
    what they read. Call it inside the transaction that records what the person asked for."""
    if to in GATES or STAGES.index(to) >= STAGES.index(gate):
        raise ValueError(f"{to} isn't a stage before {gate}")
    async with conn.transaction():
        cur = await conn.execute(
            "SELECT stage FROM posts WHERE post_id = %s AND state = 'waiting' FOR UPDATE",
            (post_id,),
        )
        row = await cur.fetchone()
        if row is None:
            raise ValueError(f"post {post_id} isn't waiting for an approval")
        if row[0] != gate:
            raise ValueError(f"post {post_id} waits at {row[0]}, not {gate}")
        await conn.execute(
            "UPDATE posts SET stage = %s, state = 'queued', attempts = 0, detail = NULL,"
            " error = NULL, run_after = now(), updated_at = now() WHERE post_id = %s",
            (to, post_id),
        )
        await conn.execute(
            "UPDATE stage_runs SET finished_at = NULL, started_at = now()"
            " WHERE post_id = %s AND stage = ANY(%s)",
            (post_id, list(STAGES[STAGES.index(to) :])),
        )


async def cancel(conn: psycopg.AsyncConnection, post_id: int) -> None:
    """Stops a post. A worker running it finds out at its next lease renewal or write; its
    attempt ends at its last sign of life (if the worker is dead, it never would end)."""
    async with conn.transaction():
        cur = await conn.execute(
            "UPDATE posts SET state = 'cancelled', lease_token = NULL, lease_until = NULL,"
            " updated_at = now() WHERE post_id = %s AND state NOT IN ('done', 'cancelled')",
            (post_id,),
        )
        if cur.rowcount == 0:
            raise ValueError(f"post {post_id} doesn't exist, or is done or cancelled already")
        await _close_dead(conn, post_id, "cancelled")


# The step a model call is made in, for its trace. A ContextVar, so steps run at once
# (asyncio.gather) each see their own.
_STEP: ContextVar[str | None] = ContextVar("blogwriter_step", default=None)


@dataclass(frozen=True, slots=True)
class StageContext:
    """What a stage's code gets: its post, its saved steps, earlier stages' outputs, and model
    calls traced to the post, stage and step."""

    conn: psycopg.AsyncConnection
    post: Post
    client: AsyncOpenAI
    settings: Settings

    async def step(self, key: str, run: Callable[[], Awaitable[Any]]) -> Any:
        """RUN's result (JSON), saved under KEY. If an earlier run of this stage saved KEY, its
        result comes back and RUN doesn't run. Either way the value comes back decoded from
        JSON, so a resumed run sees exactly what a fresh one does. Steps may run at once, under
        different keys."""
        post = self.post
        cur = await self.conn.execute(
            "SELECT output FROM steps WHERE post_id = %s AND stage = %s AND key = %s",
            (post.post_id, post.stage, key),
        )
        if (row := await cur.fetchone()) is not None:
            return row[0]
        token = _STEP.set(key)
        try:
            value = await run()
        finally:
            _STEP.reset(token)
        # FOR SHARE: a takeover under way (an UPDATE of the post) is waited for, and its new
        # token then fails the check.
        cur = await self.conn.execute(
            "INSERT INTO steps (post_id, stage, key, output)"
            " SELECT post_id, stage, %s, %s FROM posts"
            " WHERE post_id = %s AND stage = %s AND lease_token = %s FOR SHARE"
            " RETURNING output",
            (key, Jsonb(value), post.post_id, post.stage, post.lease_token),
        )
        if (row := await cur.fetchone()) is None:
            raise LeaseLost(post.post_id)
        return row[0]

    async def profile(self) -> brand.Profile:
        """The brand profile the post is written with: the version it was queued with, even if
        the brand has changed since."""
        _, profile = await brand.get(self.conn, self.post.brand, self.post.profile_version)
        return profile

    async def output(self, stage: Stage) -> Any:
        """A finished stage's output; an approval's is what the person approved."""
        cur = await self.conn.execute(
            "SELECT output FROM stage_runs"
            " WHERE post_id = %s AND stage = %s AND finished_at IS NOT NULL",
            (self.post.post_id, stage),
        )
        if (row := await cur.fetchone()) is None:
            raise LookupError(f"post {self.post.post_id} has no finished {stage}")
        return row[0]

    async def last(self, stage: Stage) -> Any:
        """A stage's last output, finished or not (None: it has none): a stage sent back to run
        again (rewind) reads what it made before."""
        cur = await self.conn.execute(
            "SELECT output FROM stage_runs WHERE post_id = %s AND stage = %s",
            (self.post.post_id, stage),
        )
        row = await cur.fetchone()
        return None if row is None else row[0]

    async def say(self, detail: str) -> None:
        """What the stage is doing now, shown in the post's status: "checking draft 2"."""
        cur = await self.conn.execute(
            "UPDATE posts SET detail = %s, updated_at = now()"
            " WHERE post_id = %s AND lease_token = %s",
            (detail, self.post.post_id, self.post.lease_token),
        )
        if cur.rowcount == 0:
            raise LeaseLost(self.post.post_id)

    async def chat(
        self,
        messages: list[ChatCompletionMessageParam],
        *,
        role: Role,
        prompt: str,
        version: str,
        cache: gateway.Cache = "auto",
        **params: Any,
    ) -> ChatCompletion:
        """A model call by ROLE's model (settings), traced to this post, stage, step and attempt,
        with its cost. Refused (OverBudget) when the post or the month has spent its cap. An
        eval post's calls skip the gateway's cache: a reply served from it would make the run's
        time and cost wrong, and could be another prompt's reply (a semantic match)."""
        await self.within_budget()
        call = gateway.Call(
            role=role,
            prompt=prompt,
            version=version,
            user_id=self.post.brand,
            post_id=self.post.post_id,
            stage=self.post.stage,
            step=_STEP.get(),
            attempt=self.post.attempts,
        )
        model = self.settings.model_for(role)
        if self.post.eval_run is not None:
            cache = "off"
        prices = costs.load(self.settings.prices_file)
        return await gateway.chat(
            self.conn, self.client, messages, call, model=model, cache=cache, prices=prices,
            **params,
        )  # fmt: skip

    async def within_budget(self) -> costs.Spend:
        """What the post may still spend; OverBudget if nothing."""
        spend = await costs.spent(self.conn, self.post.post_id, self.settings)
        if (why := spend.over()) is not None:
            raise OverBudget(why)
        return spend


# A stage's code: given its context, returns the stage's output (JSON).
Runner = Callable[[StageContext], Awaitable[Any]]
