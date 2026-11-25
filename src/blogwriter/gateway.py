"""Every LLM call goes through the LLM gateway (../llm_gateway), over its OpenAI-compatible API.
Each call names its agent (the gateway `feature`) and its brand (`user_id`), so the gateway's
budgets, traces and dashboards show cost and latency per agent and per brand. Each call is also
recorded here, in model_calls, with the post, stage, step and prompt version it was for: the
gateway doesn't know those."""

import time
from dataclasses import dataclass
from typing import Any, Literal

import openai
import psycopg
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam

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
    **params: Any,
) -> ChatCompletion:
    """One chat call through the gateway, recorded in model_calls whether it worked or not
    (CONN None: not recorded). Temperature 0 unless given: reproducible, and the gateway caches
    only reproducible requests."""
    params.setdefault("temperature", 0.0)
    gateway = {"user_id": call.user_id, "feature": call.role, "cache": cache}
    start = time.perf_counter()
    try:
        raw = await client.chat.completions.with_raw_response.create(
            model=model, messages=messages, extra_body={"gateway": gateway}, **params
        )
    except openai.OpenAIError as e:
        if conn is not None:
            ms = _ms(start)
            request_id = getattr(e, "request_id", None)
            await _record(conn, call, model, ms, request_id=request_id, error=str(e))
        raise
    completion = raw.parse()
    if conn is not None:
        usage = completion.usage
        await _record(
            conn,
            call,
            model,
            _ms(start),
            answered_by=completion.model,
            request_id=raw.headers.get("x-request-id"),
            cache=raw.headers.get("x-gateway-cache"),
            input_tokens=usage.prompt_tokens if usage else None,
            output_tokens=usage.completion_tokens if usage else None,
        )
    return completion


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
    error: str | None = None,
) -> None:
    """cost_usd stays null: the gateway computes each call's cost but doesn't send it back yet."""
    await conn.execute(
        "INSERT INTO model_calls (post_id, stage, step, role, prompt, prompt_version, requested,"
        " model, request_id, cache, input_tokens, output_tokens, ms, error)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            call.post_id,
            call.stage,
            call.step,
            call.role,
            call.prompt,
            call.version,
            requested,
            answered_by,
            request_id,
            cache,
            input_tokens,
            output_tokens,
            ms,
            error,
        ),
    )
