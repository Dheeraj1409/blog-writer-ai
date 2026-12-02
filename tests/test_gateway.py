"""Model calls against a fake gateway: what goes over the wire, and the trace each call leaves
in model_calls (a real Postgres), failed calls included."""

import json
from decimal import Decimal

import openai
import psycopg
import pytest
from fakes import fake_gateway

from blogwriter import gateway, jobs
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio

HELLO: list = [{"role": "user", "content": "Write the intro."}]
TRACE = """SELECT post_id, stage, step, role, prompt, prompt_version, requested, model,
    request_id, cache, input_tokens, output_tokens, cost_usd, error FROM model_calls"""


async def _ctx(conn: psycopg.AsyncConnection, client: openai.AsyncOpenAI) -> jobs.StageContext:
    await jobs.create(conn, brand="acme", topic="Sattu", language="en", target_words=1500)
    post = await jobs.claim(conn, jobs.STAGES, lease_s=60, max_attempts=3)
    assert post is not None
    settings = Settings(gateway_api_key="unused", writer_model="pro")  # pyright: ignore[reportArgumentType]
    return jobs.StageContext(conn, post, client, settings)


async def test_a_call_names_its_agent_and_brand_and_is_traced(
    conn: psycopg.AsyncConnection,
) -> None:
    requests: list[dict] = []
    ctx = await _ctx(conn, fake_gateway(requests))

    async def write() -> str | None:
        reply = await ctx.chat(HELLO, role="writer", prompt="write", version="3")
        return reply.choices[0].message.content

    assert await ctx.step("draft:1", write) == "ok"

    [body] = requests
    assert body["model"] == "pro"
    # Streamed, so the gateway's 60 s provider limit is between tokens, not on the whole reply.
    assert (body["stream"], body["stream_options"]) == (True, {"include_usage": True})
    assert body["gateway"] == {"user_id": "acme", "feature": "writer", "cache": "auto"}
    assert body["temperature"] == 0.0
    cur = await conn.execute(TRACE)
    assert await cur.fetchall() == [
        (
            ctx.post.post_id,
            "research",
            "draft:1",
            "writer",
            "write",
            "3",
            "pro",
            "llama3.2:latest",
            "req-1",
            "miss",
            12,
            1,
            Decimal("0.000001"),  # 13 tokens at llama3.2's $0.06/M (prices.yaml)
            None,
        )
    ]
    cur = await conn.execute("SELECT attempt FROM model_calls")
    assert await cur.fetchall() == [(1,)]  # the stage's first attempt


async def test_a_cached_reply_costs_nothing_and_an_unknown_model_has_no_cost(
    conn: psycopg.AsyncConnection,
) -> None:
    from blogwriter import costs

    prices = costs.Prices({"llama3.2": costs.Price(input=1.0, output=2.0)})
    assert costs.of_call(prices, "llama3.2:latest", "miss", 1000, 500) == 0.002
    assert costs.of_call(prices, "llama3.2", "exact_hit", 1000, 500) == 0.0
    assert costs.of_call(prices, "llama3.2", "semantic_hit", 1000, 500) == 0.0
    assert costs.of_call(prices, "gpt-5", "miss", 1000, 500) is None
    assert costs.of_call(None, "llama3.2", "miss", 1000, 500) is None

    ctx = await _ctx(conn, fake_gateway([], model="unlisted-model"))
    await ctx.chat(HELLO, role="writer", prompt="write", version="3")
    cur = await conn.execute("SELECT model, cost_usd FROM model_calls")
    assert await cur.fetchall() == [("unlisted-model", None)]


async def test_a_failed_call_is_traced_too(conn: psycopg.AsyncConnection) -> None:
    ctx = await _ctx(conn, fake_gateway([], status=500))

    with pytest.raises(openai.InternalServerError):
        await ctx.chat(HELLO, role="writer", prompt="write", version="3")

    cur = await conn.execute(TRACE)
    [row] = await cur.fetchall()
    step, model, request_id, error = row[2], row[7], row[8], row[13]
    assert (step, model, request_id) == (None, None, "req-1")
    assert "upstream down" in error


async def test_without_a_connection_a_call_is_not_recorded() -> None:
    requests: list[dict] = []
    call = gateway.Call(role="check", prompt="check", version="1", user_id="check")

    reply = await gateway.chat(
        None, fake_gateway(requests), HELLO, call, model="standard", cache="off", temperature=0.7
    )

    assert reply.choices[0].message.content == "ok"
    assert requests[0]["temperature"] == 0.7
    assert requests[0]["gateway"]["cache"] == "off"


async def test_a_long_reply_comes_back_whole_from_its_chunks() -> None:
    text = json.dumps({"title": "Sattu for summer", "sections": ["a heading"] * 20})
    call = gateway.Call(role="planner", prompt="outline", version="1", user_id="acme")
    reply = await gateway.chat(None, fake_gateway([], content=text), HELLO, call, model="standard")
    assert reply.choices[0].message.content == text
    assert reply.choices[0].finish_reason == "stop"
    assert reply.usage is not None and reply.usage.prompt_tokens == 12
    assert gateway.json_reply(reply) is not None


async def test_a_stream_that_breaks_off_is_traced_and_raised(
    conn: psycopg.AsyncConnection,
) -> None:
    ctx = await _ctx(conn, fake_gateway([], content="x" * 100, break_stream=True))

    with pytest.raises(openai.APIError, match="upstream down mid-stream"):
        await ctx.chat(HELLO, role="writer", prompt="write", version="3")

    cur = await conn.execute(TRACE)
    [row] = await cur.fetchall()
    assert row[8] == "req-1" and "upstream down mid-stream" in row[13]
