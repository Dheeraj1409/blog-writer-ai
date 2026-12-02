"""The worker: claims posts at stages it has code for, runs the stage while renewing its lease,
then records the output or the failure. Several run at once (--concurrency), in one process or
in many: a claim never hands the same post to two of them."""

import asyncio
import logging
import time
from collections.abc import Coroutine, Mapping
from typing import Any

import openai
import psycopg
from openai import AsyncOpenAI

from blogwriter import db, gateway, jobs
from blogwriter.config import Settings

log = logging.getLogger(__name__)


async def run(
    settings: Settings,
    runners: Mapping[jobs.Stage, jobs.Runner],
    *,
    concurrency: int = 1,
    drain: bool = False,
    only: int | None = None,
) -> None:
    """DRAIN: stop once nothing is runnable (posts in a retry back-off wait for the next run).
    ONLY: run that post and no other (the demo)."""
    client = gateway.make_client(settings)
    await asyncio.gather(
        *(_slot(settings, client, runners, drain, only) for _ in range(concurrency))
    )


async def _slot(
    settings: Settings,
    client: AsyncOpenAI,
    runners: Mapping[jobs.Stage, jobs.Runner],
    drain: bool,
    only: int | None,
) -> None:
    """Runs posts one after another on its own connection; reconnects if Postgres drops it."""
    while True:
        try:
            async with await db.connect(settings.database_url) as conn:
                while True:
                    post = await jobs.claim(
                        conn,
                        runners,
                        lease_s=settings.lease_s,
                        max_attempts=settings.max_attempts,
                        only=only,
                    )
                    if post is not None:
                        await run_stage(conn, client, settings, post, runners[post.stage])
                    elif drain:
                        return
                    else:
                        await asyncio.sleep(settings.poll_s)
        except psycopg.OperationalError:
            if drain:
                raise
            log.exception("lost Postgres; reconnecting in %.0f s", settings.poll_s)
            await asyncio.sleep(settings.poll_s)


async def run_stage(
    conn: psycopg.AsyncConnection,
    client: AsyncOpenAI,
    settings: Settings,
    post: jobs.Post,
    runner: jobs.Runner,
) -> None:
    """Runs POST's stage and records how it ended. If the lease is lost meanwhile (the post was
    cancelled, or another worker took it over after a stall), the stage stops and nothing more
    is written. If this worker is stopping, the post is handed back."""
    log.info("post %s: %s, attempt %s", post.post_id, post.stage, post.attempts)
    start = time.perf_counter()
    ctx = jobs.StageContext(conn, post, client, settings)
    work = asyncio.create_task(_within(runner(ctx), settings.stage_timeout_s))
    renewing = asyncio.create_task(_renew(conn, post, settings.lease_s, work))
    try:
        output = await work
    except asyncio.CancelledError:
        renewing.cancel()
        task = asyncio.current_task()
        if task is not None and task.cancelling():  # this worker is stopping
            await jobs.release(conn, post)
            raise
        log.warning("post %s: lost the lease during %s; stopped", post.post_id, post.stage)
        await jobs.lost(conn, post)
        return
    except jobs.LeaseLost:
        log.warning("post %s: lost the lease during %s; stopped", post.post_id, post.stage)
        await jobs.lost(conn, post)
        return
    except Exception as e:
        log.exception("post %s: %s failed", post.post_id, post.stage)
        try:
            await jobs.fail(
                conn,
                post,
                f"{type(e).__name__}: {e}",
                permanent=permanent(e),
                max_attempts=settings.max_attempts,
                backoff_s=settings.retry_backoff_s,
            )
        except jobs.LeaseLost:
            pass
        return
    finally:
        renewing.cancel()
    try:
        await jobs.finish(conn, post, output)
    except jobs.LeaseLost:
        log.warning("post %s: lost the lease before saving %s", post.post_id, post.stage)
        await jobs.lost(conn, post)
        return
    log.info("post %s: %s done in %.1f s", post.post_id, post.stage, time.perf_counter() - start)


def permanent(e: Exception) -> bool:
    """Whether running the stage again can't help: a Permanent error, or a gateway refusal that
    will say the same next time (the app's budget is spent, the key is wrong, the request is
    one it won't take: a guardrail, a prompt past the model's context). A rate limit, a timeout
    or a provider's outage is worth the retry."""
    if isinstance(e, jobs.Permanent):
        return True
    if isinstance(e, openai.APIStatusError):
        return e.code == "budget_exceeded" or e.status_code in (400, 401, 403, 404, 422)
    return False


async def _within(work: Coroutine[Any, Any, Any], seconds: float) -> Any:
    """A stage that hangs fails, instead of renewing its lease forever."""
    try:
        async with asyncio.timeout(seconds):
            return await work
    except TimeoutError:
        raise TimeoutError(f"the stage ran over {seconds:.0f} s") from None


async def _renew(
    conn: psycopg.AsyncConnection,
    post: jobs.Post,
    lease_s: float,
    work: asyncio.Task,
) -> None:
    """Renews the lease every third of it; when it's lost, cancels the stage."""
    while True:
        await asyncio.sleep(lease_s / 3)
        try:
            held = await jobs.renew(conn, post, lease_s)
        except psycopg.Error:
            log.exception("post %s: couldn't renew the lease", post.post_id)
            held = False
        if not held:
            work.cancel()
            return
