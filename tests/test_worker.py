"""The worker with stand-in stages against a real Postgres: a post runs through with two
approvals; a failing stage is retried and resumes from its last step; a permanent failure,
a hang and a stage that keeps failing end the post; a cancelled post's stage stops; a dead
worker's post is taken over; a stopping worker hands its post back."""

import asyncio

import psycopg
import pytest

from blogwriter import jobs, worker
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio


async def _new(conn: psycopg.AsyncConnection) -> int:
    return await jobs.create(conn, brand="acme", topic="Sattu", language="en", target_words=1500)


async def _post(conn: psycopg.AsyncConnection, post_id: int) -> jobs.Post:
    post = await jobs.get(conn, post_id)
    assert post is not None
    return post


async def test_a_post_runs_to_its_draft_through_two_approvals(
    conn: psycopg.AsyncConnection, settings: Settings
) -> None:
    post_id = await _new(conn)
    ran: list[str] = []

    async def stage(ctx: jobs.StageContext) -> dict:
        ran.append(ctx.post.stage)
        return {"made": ctx.post.stage}

    runners = {s: stage for s in jobs.STAGES if s not in jobs.GATES}

    await worker.run(settings, runners, drain=True)
    assert ran == ["research", "outline"]
    assert (await _post(conn, post_id)).stage == "approve_outline"
    await jobs.approve(conn, post_id)
    await worker.run(settings, runners, drain=True)
    assert ran[2:] == ["draft", "score"]
    assert (await _post(conn, post_id)).stage == "approve_final"
    await jobs.approve(conn, post_id)
    await worker.run(settings, runners, drain=True)

    assert ran[4:] == ["publish"]
    assert (await _post(conn, post_id)).state == "done"


async def test_a_failed_stage_resumes_from_its_last_step(
    conn: psycopg.AsyncConnection, settings: Settings
) -> None:
    post_id = await _new(conn)
    searches = reads = 0

    async def search() -> list[str]:
        nonlocal searches
        searches += 1
        return ["https://example.test/sattu"]

    async def read() -> str:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise RuntimeError("page timed out")
        return "Sattu is roasted gram flour."

    async def research(ctx: jobs.StageContext) -> dict:
        urls = await ctx.step("search", search)
        return {"urls": urls, "text": await ctx.step("read", read)}

    await worker.run(settings, {"research": research}, drain=True)

    assert (searches, reads) == (1, 2)
    post = await _post(conn, post_id)
    assert (post.stage, post.error) == ("outline", None)


async def test_a_stage_that_keeps_failing_fails_the_post(
    conn: psycopg.AsyncConnection, settings: Settings
) -> None:
    post_id = await _new(conn)
    calls = 0

    async def down(ctx: jobs.StageContext) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("search API down")

    await worker.run(settings, {"research": down}, drain=True)

    assert calls == settings.max_attempts
    post = await _post(conn, post_id)
    assert (post.state, post.error) == ("failed", "RuntimeError: search API down")


async def test_a_permanent_failure_is_not_retried(
    conn: psycopg.AsyncConnection, settings: Settings
) -> None:
    post_id = await _new(conn)
    calls = 0

    async def over_budget(ctx: jobs.StageContext) -> None:
        nonlocal calls
        calls += 1
        raise jobs.Permanent("the post's cost cap is spent")

    await worker.run(settings, {"research": over_budget}, drain=True)

    assert calls == 1
    assert (await _post(conn, post_id)).state == "failed"


async def test_a_stage_that_hangs_fails(conn: psycopg.AsyncConnection, settings: Settings) -> None:
    post_id = await _new(conn)

    async def hang(ctx: jobs.StageContext) -> None:
        await asyncio.sleep(30)

    quick = settings.model_copy(update={"stage_timeout_s": 0.2, "max_attempts": 1})
    await worker.run(quick, {"research": hang}, drain=True)

    post = await _post(conn, post_id)
    assert post.state == "failed"
    assert post.error is not None and "ran over" in post.error


async def test_a_cancelled_post_stops_its_stage(
    conn: psycopg.AsyncConnection, settings: Settings
) -> None:
    post_id = await _new(conn)
    started, stopped = asyncio.Event(), asyncio.Event()

    async def slow(ctx: jobs.StageContext) -> None:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.set()
            raise

    running = asyncio.create_task(worker.run(settings, {"research": slow}, drain=True))
    await asyncio.wait_for(started.wait(), 5)
    await jobs.cancel(conn, post_id)
    await asyncio.wait_for(running, 5)  # the next renewal finds the lease gone

    assert stopped.is_set()
    assert (await _post(conn, post_id)).state == "cancelled"


async def test_a_dead_workers_post_is_taken_over(
    conn: psycopg.AsyncConnection, settings: Settings
) -> None:
    post_id = await _new(conn)
    # A worker claims the post and dies: it never renews.
    assert await jobs.claim(conn, ["research"], lease_s=0.05, max_attempts=3) is not None
    await asyncio.sleep(0.1)
    attempts: list[int] = []

    async def research(ctx: jobs.StageContext) -> dict:
        attempts.append(ctx.post.attempts)
        return {}

    await worker.run(settings, {"research": research}, drain=True)

    assert attempts == [2]
    assert (await _post(conn, post_id)).stage == "outline"


async def test_a_stopping_worker_hands_its_post_back(
    conn: psycopg.AsyncConnection, settings: Settings
) -> None:
    post_id = await _new(conn)
    started = asyncio.Event()

    async def slow(ctx: jobs.StageContext) -> None:
        started.set()
        await asyncio.sleep(30)

    running = asyncio.create_task(worker.run(settings, {"research": slow}))
    await asyncio.wait_for(started.wait(), 5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    post = await _post(conn, post_id)
    assert (post.state, post.attempts) == ("queued", 0)
