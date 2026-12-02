"""A crash, for real: a worker process running the draft stage is killed (SIGKILL: no handler
runs, nothing is handed back) halfway through. Another worker takes the post over once the dead
one's lease runs out, and finishes the stage from its saved steps: nothing the dead worker saved
is asked again, the dead worker's attempt is closed as lost at its last renewal, and the post
goes on to the scorecard as if nothing happened (the spec: "a crash resumes from the last
finished stage instead of starting over"; here, from the last finished step). And a stop, the
way Docker or systemd stop a process (SIGTERM): the worker hands the post back at once."""

import asyncio
import signal
import socket
import sys
import time
from pathlib import Path

import fakes
import psycopg
import pytest
from test_writer import DRAFTING, _at_draft, model

from blogwriter import gateway, jobs, pipeline, trace, worker
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio

CHILD = Path(__file__).with_name("crashing_worker.py")


async def _steps(conn: psycopg.AsyncConnection, post_id: int) -> set[str]:
    cur = await conn.execute(
        "SELECT key FROM steps WHERE post_id = %s AND stage = 'draft'", (post_id,)
    )
    return {key for (key,) in await cur.fetchall()}


async def _started(url: str, log: Path) -> asyncio.subprocess.Process:
    out = log.open("w")
    try:
        return await asyncio.create_subprocess_exec(
            sys.executable, str(CHILD), url, stdout=out, stderr=out
        )
    finally:
        out.close()


async def _until_steps(
    conn: psycopg.AsyncConnection, post_id: int, child: asyncio.subprocess.Process, log: Path
) -> None:
    """Until the child has saved 4 of the draft's steps (4 parts written)."""
    deadline = time.monotonic() + 60
    while len(await _steps(conn, post_id)) < 4:
        assert child.returncode is None, f"the worker stopped: see {log}"
        assert time.monotonic() < deadline, "the worker saved no steps in 60 s"
        await asyncio.sleep(0.02)


async def test_a_stopped_worker_hands_its_post_back_at_once(
    conn: psycopg.AsyncConnection, url: str, tmp_path: Path
) -> None:
    post_id = await _at_draft(conn)
    log = tmp_path / "worker.log"
    child = await _started(url, log)
    try:
        await _until_steps(conn, post_id, child, log)
        child.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(child.wait(), 10) == 143
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    post = await jobs.get(conn, post_id)
    # Queued again, the attempt not counted: another worker takes it now, not in a minute.
    assert post is not None and (post.state, post.attempts, post.lease_token) == ("queued", 0, None)
    [stopped] = (await trace.of(conn, post_id)).attempts
    assert stopped.outcome == "released" and stopped.steps_made >= 4
    assert "running posts handed back" in log.read_text()


async def test_a_worker_killed_mid_stage_is_taken_over_and_nothing_saved_is_asked_again(
    conn: psycopg.AsyncConnection,
    url: str,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    post_id = await _at_draft(conn)
    log = tmp_path / "worker.log"
    child = await _started(url, log)
    try:
        await _until_steps(conn, post_id, child, log)
        child.send_signal(signal.SIGKILL)
        await child.wait()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    saved = await _steps(conn, post_id)
    cur = await conn.execute("SELECT max(call_id) FROM model_calls WHERE post_id = %s", (post_id,))
    (last_call,) = await cur.fetchone()  # type: ignore[misc]
    post = await jobs.get(conn, post_id)
    # Killed, it handed nothing back: the post is still leased to it.
    assert post is not None and (post.state, post.attempts) == ("running", 1)

    while True:  # its lease runs out (LEASE_S 1 s in the child)
        cur = await conn.execute(
            "SELECT lease_until < now() FROM posts WHERE post_id = %s", (post_id,)
        )
        if (await cur.fetchone())[0]:  # type: ignore[index]
            break
        await asyncio.sleep(0.05)
    requests: list[dict] = []
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=model)
    )
    await worker.run(settings, DRAFTING, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("score", "queued")
    checked = await pipeline.drafted(conn, post_id)
    assert checked.passed and len(checked.draft.parts) == 11
    # Nothing the dead worker saved was asked again: the new worker's calls are all for other
    # steps. A step it was in the middle of may have been asked twice, no more.
    cur = await conn.execute(
        "SELECT step FROM model_calls WHERE post_id = %s AND call_id > %s", (post_id, last_call)
    )
    after = {step for (step,) in await cur.fetchall()}
    assert after and not after & saved
    cur = await conn.execute(
        "SELECT step FROM model_calls WHERE post_id = %s AND step IS NOT NULL"
        " GROUP BY step HAVING count(*) > 1",
        (post_id,),
    )
    assert len(await cur.fetchall()) <= 1

    t = await trace.of(conn, post_id)
    dead, took_over = t.attempts
    assert (dead.outcome, dead.worker) == ("lost", f"{socket.gethostname()}:{child.pid}")
    assert dead.error is not None and dead.error.startswith("its worker stopped renewing")
    # It ended at its last sign of life: its last step, if that came after its last renewal.
    assert dead.steps_made == len(saved) and len(dead.calls) >= len(saved)
    assert dead.ended_at is not None and dead.ended_at >= max(c.at for c in dead.calls)
    assert (took_over.outcome, took_over.worker, took_over.n) == ("done", jobs.me(), 2)
    assert took_over.steps_before == len(saved) >= 4
    assert t.crashes == 1 and t.machine_s == pytest.approx(dead.seconds + took_over.seconds)
