"""Costs, caps and the trace, with stand-in stages through the worker, against a real Postgres
and a fake gateway: each call's cost from prices.yaml; a post over its cap, the month over its
cap, and a call of unknown cost stop the post at its next call, and a raised cap resumes it from
its saved steps; the gateway's own budget refusal isn't retried; each attempt is recorded, a dead
worker's closed at its last sign of life; the trace and the month's spend as the CLI shows them."""

import argparse
import asyncio
from pathlib import Path

import fakes
import httpx2 as httpx
import openai
import psycopg
import pytest

from blogwriter import cli, costs, gateway, jobs, trace, worker
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio

# The fake gateway's usage: 12 tokens in, 1 out, at llama3.2's $0.06/M: $0.00000078, recorded
# to the micro-dollar.
CALL_USD = 0.000001


async def _new(conn: psycopg.AsyncConnection) -> int:
    return await jobs.create(conn, brand="acme", topic="Sattu", language="en", target_words=1500)


async def _post(conn: psycopg.AsyncConnection, post_id: int) -> jobs.Post:
    post = await jobs.get(conn, post_id)
    assert post is not None
    return post


def _gateway(monkeypatch: pytest.MonkeyPatch, requests: list[dict], **kwargs: object) -> None:
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(requests, **kwargs)
    )


async def _three_calls(ctx: jobs.StageContext) -> dict:
    """A stage of three steps, a model call each."""
    for n in range(3):

        async def ask() -> str | None:
            reply = await ctx.chat([], role="research", prompt="plan", version="1")
            return reply.choices[0].message.content

        await ctx.step(f"ask:{n}", ask)
    return {}


RESEARCH = {"research": _three_calls}


async def test_a_post_over_its_cap_stops_at_its_next_call_and_resumes_once_raised(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests: list[dict] = []
    _gateway(monkeypatch, requests)
    post_id = await _new(conn)
    tight = settings.model_copy(update={"post_budget_usd": 2 * CALL_USD})

    await worker.run(tight, RESEARCH, drain=True)

    post = await _post(conn, post_id)
    # Two calls spent the cap; the third was refused before it reached the gateway, and the
    # post failed at once: another attempt can't spend money the cap doesn't have.
    assert len(requests) == 2 and (post.state, post.attempts) == ("failed", 1)
    assert post.error is not None and post.error.startswith("OverBudget: post")
    assert f"`blogwriter post budget {post_id} USD`" in post.error
    spend = await costs.spent(conn, post_id, tight)
    assert (spend.post_usd, spend.post_cap, spend.left) == (2 * CALL_USD, 2 * CALL_USD, 0)

    await cli._post(
        tight, argparse.Namespace(action="budget", post_id=post_id, usd="$0.50")
    )  # fmt: skip
    assert f"post {post_id}: cap $0.50 (₹43), spent $0.0000" in capsys.readouterr().out
    await jobs.retry(conn, post_id)
    await worker.run(tight, RESEARCH, drain=True)

    # Only the third step asks: the first two are saved.
    assert len(requests) == 3 and (await _post(conn, post_id)).stage == "outline"
    await costs.set_cap(conn, post_id, None)
    assert (await costs.spent(conn, post_id, tight)).post_cap == tight.post_budget_usd


async def test_the_months_spend_stops_every_post_and_last_months_doesnt_count(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[dict] = []
    _gateway(monkeypatch, requests)
    month = settings.model_copy(update={"month_budget_usd": 1.0})
    # Calls for no post count too (brand setup's voice draft, the labelled sets' runs).
    spent = (
        "INSERT INTO model_calls (role, prompt, prompt_version, requested, model, cost_usd, ms,"
        " created_at) VALUES ('planner', 'voice', '1', 'pro', 'x', %s, 1, %s)"
    )
    await conn.execute(spent, (5.0, "2020-01-15"))  # another month
    await conn.execute(spent, (0.99, "now"))
    first = await _new(conn)
    await worker.run(month, RESEARCH, drain=True)
    assert len(requests) == 3 and (await _post(conn, first)).stage == "outline"

    await conn.execute(spent, (0.01, "now"))  # the month is at $1.000003
    second = await _new(conn)
    await worker.run(month, RESEARCH, drain=True)

    post = await _post(conn, second)
    assert len(requests) == 3 and post.state == "failed"
    assert post.error is not None and "this month's posts have cost $1.00" in post.error


async def test_a_call_of_unknown_cost_stops_the_post(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[dict] = []
    _gateway(monkeypatch, requests, model="a-new-model")
    post_id = await _new(conn)

    await worker.run(settings, RESEARCH, drain=True)

    post = await _post(conn, post_id)
    assert len(requests) == 1 and post.state == "failed"
    assert post.error is not None and "calls to a-new-model is unknown" in post.error
    assert "prices.yaml" in post.error


async def test_a_reply_from_the_gateways_cache_costs_nothing(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gateway(monkeypatch, [], cache="exact_hit")
    post_id = await _new(conn)
    await worker.run(settings, RESEARCH, drain=True)
    t = await trace.of(conn, post_id)
    assert (t.cost_usd, t.unpriced, t.stages[0].cache_hits) == (0, 0, 3)


async def test_the_gateways_budget_refusal_fails_the_post_without_a_retry(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[dict] = []
    _gateway(monkeypatch, requests, status=429, code="budget_exceeded")
    post_id = await _new(conn)

    await worker.run(settings, RESEARCH, drain=True)

    post = await _post(conn, post_id)
    assert len(requests) == 1 and (post.state, post.attempts) == ("failed", 1)
    assert post.error is not None and "monthly budget is spent" in post.error


async def test_an_outage_is_retried_and_a_bad_request_isnt() -> None:
    def error(status: int, code: str | None = None) -> Exception:
        response = httpx.Response(status, request=httpx.Request("POST", "http://g/v1"))
        return openai.APIStatusError("x", response=response, body={"message": "x", "code": code})

    assert not worker.permanent(error(502))
    assert not worker.permanent(error(429, "rate_limit_exceeded"))
    assert worker.permanent(error(429, "budget_exceeded"))
    assert worker.permanent(error(400)) and worker.permanent(error(401))
    assert worker.permanent(jobs.OverBudget("x")) and not worker.permanent(TimeoutError())


async def test_each_attempt_is_recorded_and_a_dead_workers_ends_at_its_last_renewal(
    conn: psycopg.AsyncConnection, settings: Settings
) -> None:
    post_id = await _new(conn)
    # A worker claims the post, renews once, and dies.
    dead = await jobs.claim(conn, ["research"], lease_s=0.2, max_attempts=3, worker="gone:1")
    assert dead is not None
    await asyncio.sleep(0.05)
    assert await jobs.renew(conn, dead, 0.2)
    await asyncio.sleep(0.3)
    failures = 0

    async def flaky(ctx: jobs.StageContext) -> dict:
        nonlocal failures
        if failures == 0:
            failures += 1
            raise RuntimeError("the page timed out")
        return {}

    await worker.run(settings, {"research": flaky}, drain=True)

    cur = await conn.execute(
        "SELECT n, worker, outcome, error, ended_at - started_at, alive_at = ended_at"
        " FROM attempts WHERE post_id = %s ORDER BY started_at",
        (post_id,),
    )
    rows = await cur.fetchall()
    assert [(n, w == jobs.me(), outcome) for n, w, outcome, *_ in rows] == [
        (1, False, "lost"),
        (2, True, "failed"),
        (3, True, "done"),
    ]
    lost = rows[0]
    assert lost[3].startswith("its worker stopped renewing")
    assert lost[4].total_seconds() == pytest.approx(0.05, abs=0.04)  # to its renewal, not later
    assert lost[5] and rows[1][3] == "RuntimeError: the page timed out"

    t = await trace.of(conn, post_id)
    assert t.crashes == 1 and [a.outcome for a in t.attempts] == ["lost", "failed", "done"]
    assert t.machine_s == pytest.approx(sum(a.seconds for a in t.attempts))


async def test_a_cancel_closes_the_attempt_and_a_stopping_worker_releases_it(
    conn: psycopg.AsyncConnection, settings: Settings
) -> None:
    post_id = await _new(conn)
    assert await jobs.claim(conn, ["research"], lease_s=60, max_attempts=3) is not None
    await jobs.cancel(conn, post_id)
    other = await _new(conn)
    started = asyncio.Event()

    async def slow(ctx: jobs.StageContext) -> None:
        started.set()
        await asyncio.sleep(30)

    running = asyncio.create_task(worker.run(settings, {"research": slow}))
    await asyncio.wait_for(started.wait(), 5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    cur = await conn.execute("SELECT post_id, outcome, error FROM attempts ORDER BY started_at")
    assert await cur.fetchall() == [(post_id, "lost", "cancelled"), (other, "released", None)]


async def test_the_trace_and_the_months_spend_as_the_cli_shows_them(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _gateway(monkeypatch, [])
    post_id = await _new(conn)
    await worker.run(settings, RESEARCH, drain=True)

    assert await cli._trace(conn, settings, post_id, every=True) == 0
    out = capsys.readouterr().out
    assert "cost:    $0.0000 of its $0.70 cap (₹0.00 of ₹60)" in out
    assert "of machine time (the spec: under 10 min)" in out
    assert f"research #1 by {jobs.me()}" in out and "done after" in out
    assert "3 steps; 3 calls" in out
    assert "research/ask:0" in out and "plan@1" in out and "$0.00000" in out

    assert await cli._costs(settings, argparse.Namespace()) == 0
    out = capsys.readouterr().out
    assert "$0.0000 (₹0.00) of the $20.00 cap, 0.0%" in out
    assert f"{post_id:>5}    0.0000  Sattu" in out and "research        3" in out


async def test_prices_come_from_the_file_and_a_missing_file_prices_nothing(
    tmp_path: Path,
) -> None:
    file = tmp_path / "prices.yaml"
    file.write_text("big-model: {input: 2.5, output: 10}\n")
    prices = costs.load(file)
    assert costs.of_call(prices, "big-model", "miss", 10_000, 1_000) == 0.035
    assert costs.load(tmp_path / "none.yaml").root == {}
    shipped = costs.load(Path("prices.yaml"))
    assert shipped.of("llama3.2") == costs.Price(input=0.06, output=0.06)
