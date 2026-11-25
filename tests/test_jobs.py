"""The job state machine against a real Postgres, without the worker: claims and leases,
stages and approvals, steps saved and skipped after a crash, a worker that lost its lease
writing nothing, retries, back-off and giving up."""

import asyncio

import psycopg
import pytest

from blogwriter import db, jobs

pytestmark = pytest.mark.anyio

LEASE = 60.0


async def _new(conn: psycopg.AsyncConnection, topic: str = "Sattu for summer") -> int:
    return await jobs.create(conn, brand="acme", topic=topic, language="en", target_words=1500)


async def _claim(
    conn: psycopg.AsyncConnection, stages=jobs.STAGES, max_attempts: int = 3
) -> jobs.Post | None:
    return await jobs.claim(conn, stages, lease_s=LEASE, max_attempts=max_attempts)


async def _expire(conn: psycopg.AsyncConnection, post_id: int) -> None:
    """The worker holding the post died: its lease runs out."""
    await conn.execute(
        "UPDATE posts SET lease_until = now() - interval '1 second' WHERE post_id = %s",
        (post_id,),
    )


def _ctx(conn: psycopg.AsyncConnection, post: jobs.Post) -> jobs.StageContext:
    return jobs.StageContext(conn, post, client=None, settings=None)  # type: ignore[arg-type]


async def _post(conn: psycopg.AsyncConnection, post_id: int) -> jobs.Post:
    post = await jobs.get(conn, post_id)
    assert post is not None
    return post


async def test_a_claim_leases_the_oldest_runnable_post(conn: psycopg.AsyncConnection) -> None:
    first, second = await _new(conn), await _new(conn)

    post = await _claim(conn)

    assert post is not None and post.post_id == first
    assert (post.state, post.attempts, post.brand) == ("running", 1, "acme")
    assert post.lease_token is not None
    assert jobs.status(post) == "Researching"
    other = await _claim(conn)
    assert other is not None and other.post_id == second
    assert await _claim(conn) is None


async def test_a_worker_claims_only_the_stages_it_runs(conn: psycopg.AsyncConnection) -> None:
    await _new(conn)
    assert await _claim(conn, ["outline"]) is None


async def test_two_workers_never_get_the_same_post(conn: psycopg.AsyncConnection, url: str) -> None:
    await _new(conn)
    await _new(conn)
    async with await db.connect(url) as other:
        a, b = await asyncio.gather(_claim(conn), _claim(other))
        assert a is not None and b is not None and a.post_id != b.post_id
        assert await asyncio.gather(_claim(conn), _claim(other)) == [None, None]


async def test_a_post_moves_on_and_waits_at_approvals(conn: psycopg.AsyncConnection) -> None:
    post_id = await _new(conn)

    for stage in ("research", "outline"):
        post = await _claim(conn)
        assert post is not None and post.stage == stage
        await jobs.finish(conn, post, {"made": stage})

    post = await _post(conn, post_id)
    assert (post.stage, post.state) == ("approve_outline", "waiting")
    assert jobs.status(post) == "Outline ready for review"
    assert await _claim(conn) is None  # no worker runs an approval
    assert await jobs.approve(conn, post_id) == "approve_outline"
    post = await _post(conn, post_id)
    assert (post.stage, post.state, post.attempts) == ("draft", "queued", 0)
    cur = await conn.execute(
        "SELECT stage, output FROM stage_runs WHERE post_id = %s AND finished_at IS NOT NULL"
        " ORDER BY started_at",
        (post_id,),
    )
    assert await cur.fetchall() == [
        ("research", {"made": "research"}),
        ("outline", {"made": "outline"}),
        ("approve_outline", {"approved": True}),
    ]
    with pytest.raises(ValueError, match="isn't waiting"):
        await jobs.approve(conn, post_id)


async def test_after_the_last_stage_the_post_is_drafted(conn: psycopg.AsyncConnection) -> None:
    post_id = await _new(conn)
    await conn.execute("UPDATE posts SET stage = 'publish' WHERE post_id = %s", (post_id,))
    post = await _claim(conn)
    assert post is not None

    await jobs.finish(conn, post, {"preview": "https://example.test/?p=1"})

    post = await _post(conn, post_id)
    assert (post.stage, post.state, jobs.status(post)) == ("publish", "done", "Drafted")


async def test_saved_steps_do_not_run_again_after_a_crash(conn: psycopg.AsyncConnection) -> None:
    post_id = await _new(conn)
    ran: list[int] = []

    async def work(n: int) -> dict:
        ran.append(n)
        return {"n": n}

    post = await _claim(conn)
    assert post is not None
    assert await _ctx(conn, post).step("search", lambda: work(1)) == {"n": 1}
    await _expire(conn, post_id)  # the worker died before the next step

    again = await _claim(conn)
    assert again is not None and again.post_id == post_id and again.attempts == 2
    ctx = _ctx(conn, again)
    assert await ctx.step("search", lambda: work(99)) == {"n": 1}
    assert await ctx.step("read", lambda: work(2)) == {"n": 2}
    assert ran == [1, 2]


async def test_a_step_comes_back_as_json_either_way(conn: psycopg.AsyncConnection) -> None:
    await _new(conn)
    post = await _claim(conn)
    assert post is not None

    async def pair() -> tuple[int, int]:
        return (1, 2)

    ctx = _ctx(conn, post)
    assert await ctx.step("pair", pair) == [1, 2]
    assert await ctx.step("pair", pair) == [1, 2]


async def test_a_worker_that_lost_its_lease_writes_nothing(conn: psycopg.AsyncConnection) -> None:
    post_id = await _new(conn)
    old = await _claim(conn)
    assert old is not None
    await _expire(conn, post_id)
    new = await _claim(conn)
    assert new is not None

    async def value() -> str:
        return "stale"

    stale = _ctx(conn, old)
    with pytest.raises(jobs.LeaseLost):
        await stale.step("search", value)
    with pytest.raises(jobs.LeaseLost):
        await stale.say("still here")
    with pytest.raises(jobs.LeaseLost):
        await jobs.finish(conn, old, {"stale": True})
    with pytest.raises(jobs.LeaseLost):
        await jobs.fail(conn, old, "boom", permanent=True, max_attempts=3, backoff_s=0)
    assert not await jobs.renew(conn, old, LEASE)
    cur = await conn.execute("SELECT count(*) FROM steps")
    assert await cur.fetchone() == (0,)

    await jobs.finish(conn, new, {"fresh": True})
    assert (await _post(conn, post_id)).stage == "outline"


async def test_a_failed_attempt_backs_off_then_the_post_fails(
    conn: psycopg.AsyncConnection,
) -> None:
    post_id = await _new(conn)
    post = await _claim(conn, max_attempts=2)
    assert post is not None

    await jobs.fail(conn, post, "boom", permanent=False, max_attempts=2, backoff_s=60)

    after = await _post(conn, post_id)
    assert (after.state, after.error) == ("queued", "boom")
    assert await _claim(conn, max_attempts=2) is None  # backing off
    await conn.execute("UPDATE posts SET run_after = now() WHERE post_id = %s", (post_id,))
    post = await _claim(conn, max_attempts=2)
    assert post is not None and post.attempts == 2
    await jobs.fail(conn, post, "boom again", permanent=False, max_attempts=2, backoff_s=60)
    after = await _post(conn, post_id)
    assert (after.state, after.error, jobs.status(after)) == (
        "failed",
        "boom again",
        "Failed at research",
    )

    assert await jobs.retry(conn, post_id) == "research"
    post = await _claim(conn, max_attempts=2)
    assert post is not None and post.attempts == 1
    with pytest.raises(ValueError, match="hasn't failed"):
        await jobs.retry(conn, post_id)


async def test_a_permanent_failure_fails_at_once(conn: psycopg.AsyncConnection) -> None:
    post_id = await _new(conn)
    post = await _claim(conn)
    assert post is not None

    await jobs.fail(conn, post, "over budget", permanent=True, max_attempts=3, backoff_s=60)

    assert (await _post(conn, post_id)).state == "failed"


async def test_a_stage_that_keeps_crashing_fails(conn: psycopg.AsyncConnection) -> None:
    post_id = await _new(conn)
    for _ in range(2):
        assert await _claim(conn, max_attempts=2) is not None
        await _expire(conn, post_id)

    assert await _claim(conn, max_attempts=2) is None

    post = await _post(conn, post_id)
    assert (post.state, post.attempts) == ("failed", 2)
    assert post.error is not None and post.error.startswith("gave up after 2 attempts; last:")


async def test_cancelling_takes_the_lease_away(conn: psycopg.AsyncConnection) -> None:
    post_id = await _new(conn)
    post = await _claim(conn)
    assert post is not None

    await jobs.cancel(conn, post_id)

    assert not await jobs.renew(conn, post, LEASE)
    with pytest.raises(jobs.LeaseLost):
        await jobs.finish(conn, post, {})
    assert jobs.status(await _post(conn, post_id)) == "Cancelled"
    with pytest.raises(ValueError, match="cancelled already"):
        await jobs.cancel(conn, post_id)


async def test_a_released_post_goes_back_without_using_an_attempt(
    conn: psycopg.AsyncConnection,
) -> None:
    post_id = await _new(conn)
    post = await _claim(conn)
    assert post is not None

    await jobs.release(conn, post)

    assert (await _post(conn, post_id)).state == "queued"
    again = await _claim(conn)
    assert again is not None and again.attempts == 1


async def test_a_stage_reads_earlier_outputs_and_reports_progress(
    conn: psycopg.AsyncConnection,
) -> None:
    post_id = await _new(conn)
    post = await _claim(conn)
    assert post is not None
    await jobs.finish(conn, post, {"brief": "sattu"})
    post = await _claim(conn)
    assert post is not None
    ctx = _ctx(conn, post)

    assert await ctx.output("research") == {"brief": "sattu"}
    with pytest.raises(LookupError):
        await ctx.output("draft")
    await ctx.say("drafting headings")
    assert jobs.status(await _post(conn, post_id)) == "Planning: drafting headings"
    await jobs.finish(conn, post, {})
    assert (await _post(conn, post_id)).detail is None
