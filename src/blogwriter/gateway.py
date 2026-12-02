"""Every LLM call goes through the LLM gateway (../llm_gateway), over its OpenAI-compatible API.
Each call names its agent (the gateway `feature`) and its brand (`user_id`), so the gateway's
budgets, traces and dashboards show cost and latency per agent and per brand. Each call is also
recorded here, in model_calls, with the post, stage, step, attempt and prompt version it was
for (the gateway doesn't know those), and its cost: the gateway prices each call but doesn't
send the price back, so it's worked out here from the tokens and prices.yaml (costs.py).

Every call streams, and the reply is put together here. The gateway gives a provider 60 s
between bytes, and HAProxy in front of it 130 s; a reply that isn't streamed sends no byte
until it's done, and a 500-token answer from llama3.2 on this laptop's CPU takes longer than
that (the first outlines failed with a 504 three times over). Streamed, the limits apply
between tokens."""

import json
import time
from dataclasses import dataclass
from typing import Any, Literal

import httpx2 as httpx
import openai
import psycopg
from openai import AsyncOpenAI, AsyncStream
from openai.types.chat import ChatCompletion, ChatCompletionChunk, ChatCompletionMessageParam

from blogwriter import costs
from blogwriter.config import Role, Settings

# The agents' features, and `blogwriter check`'s.
Feature = Role | Literal["check"]
# auto: the feature's cache rule in the gateway (by default an exact match, per user).
# off: evals, so latency and cost are measured, not served from the cache.
Cache = Literal["auto", "refresh", "off"]


@dataclass(frozen=True, slots=True)
class Call:
    """What a model call is for. The trace records it with the call."""

    role: Feature
    prompt: str  # the prompt's name, e.g. outline
    version: str  # bumped whenever the prompt's text changes
    user_id: str  # the brand's slug: the gateway keeps budgets and cache per user
    post_id: int | None = None
    stage: str | None = None
    step: str | None = None
    attempt: int | None = None  # the stage's attempt (posts.attempts)


def make_client(settings: Settings, *, max_retries: int = 2) -> AsyncOpenAI:
    """A few retries: jobs run in the background, so a 429 from the gateway's rate limit can
    wait and go again (a budget 429 says x-should-retry: false, which the SDK obeys). Provider
    errors are the gateway's job: it retries and falls back to another model in the tier."""
    return AsyncOpenAI(
        base_url=settings.gateway_url,
        api_key=settings.gateway_api_key.get_secret_value(),
        max_retries=max_retries,
        timeout=settings.gateway_timeout_s,
    )


async def chat(
    conn: psycopg.AsyncConnection | None,
    client: AsyncOpenAI,
    messages: list[ChatCompletionMessageParam],
    call: Call,
    *,
    model: str,
    cache: Cache = "auto",
    prices: costs.Prices | None = None,
    **params: Any,
) -> ChatCompletion:
    """One chat call through the gateway, streamed and put together, recorded in model_calls
    whether it worked or not (CONN None: not recorded), with its cost at PRICES (None: unknown).
    Temperature 0 unless given: reproducible, and the gateway caches only reproducible
    requests."""
    params.setdefault("temperature", 0.0)
    gateway = {"user_id": call.user_id, "feature": call.role, "cache": cache}
    start = time.perf_counter()
    request_id = None
    try:
        raw = await client.chat.completions.with_raw_response.create(
            model=model,
            messages=messages,
            extra_body={"gateway": gateway},
            stream=True,
            stream_options={"include_usage": True},
            **params,
        )
        request_id = raw.headers.get("x-request-id")
        completion = await _collect(raw.parse())
    except (openai.OpenAIError, httpx.HTTPError) as e:  # an HTTP error: the stream broke off
        if conn is not None:
            request_id = getattr(e, "request_id", None) or request_id
            await _record(conn, call, model, _ms(start), request_id=request_id, error=str(e))
        raise
    if conn is not None:
        usage = completion.usage
        hit = raw.headers.get("x-gateway-cache")
        tokens_in = usage.prompt_tokens if usage else None
        tokens_out = usage.completion_tokens if usage else None
        await _record(
            conn,
            call,
            model,
            _ms(start),
            answered_by=completion.model,
            request_id=request_id,
            cache=hit,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cost_usd=costs.of_call(prices, completion.model, hit, tokens_in, tokens_out),
        )
    return completion


async def _collect(chunks: AsyncStream[ChatCompletionChunk]) -> ChatCompletion:
    """A streamed reply as the completion it adds up to. An error the gateway sends mid-stream
    is raised by the SDK as an APIError."""
    parts: list[str] = []
    first: ChatCompletionChunk | None = None
    finish, usage = None, None
    async for chunk in chunks:
        first = first or chunk
        usage = chunk.usage or usage
        for choice in chunk.choices:
            parts.append(choice.delta.content or "")
            finish = choice.finish_reason or finish
    if first is None:
        raise openai.APIError("the stream ended before any reply", request=None, body=None)  # type: ignore[arg-type]
    return ChatCompletion.model_validate(
        {
            "id": first.id,
            "object": "chat.completion",
            "created": first.created,
            "model": first.model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "".join(parts)},
                    "finish_reason": finish or "stop",
                }
            ],
            "usage": usage.model_dump() if usage else None,
        }
    )


def _ms(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)


async def _record(
    conn: psycopg.AsyncConnection,
    call: Call,
    requested: str,
    ms: int,
    *,
    answered_by: str | None = None,
    request_id: str | None = None,
    cache: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_usd: float | None = None,
    error: str | None = None,
) -> None:
    """COST_USD None: unknown (no price for the model), or a failed call."""
    await conn.execute(
        "INSERT INTO model_calls (post_id, stage, step, attempt, role, prompt, prompt_version,"
        " requested, model, request_id, cache, input_tokens, output_tokens, cost_usd, ms, error)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            call.post_id,
            call.stage,
            call.step,
            call.attempt,
            call.role,
            call.prompt,
            call.version,
            requested,
            answered_by,
            request_id,
            cache,
            input_tokens,
            output_tokens,
            cost_usd,
            ms,
            error,
        ),
    )


def json_schema(name: str, schema: dict) -> dict:
    """A response_format that holds the reply to SCHEMA (Ollama and OpenAI enforce it)."""
    return {"type": "json_schema", "json_schema": {"name": name, "schema": schema, "strict": True}}


def json_reply(reply: ChatCompletion) -> dict | None:
    """The reply's JSON object, or None if it isn't one."""
    try:
        data = json.loads(reply.choices[0].message.content or "")
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
