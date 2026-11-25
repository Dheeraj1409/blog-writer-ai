"""Fakes the tests share."""

import json

import httpx2 as httpx  # the HTTP library the openai SDK runs on
from openai import AsyncOpenAI

from blogwriter import brand, voice

WORDS = " ".join(["Stir the sattu into a little water first, then top up the glass."] * 12)


def sample(n: int, language: str = "en", text: str = WORDS) -> voice.Sample:
    return voice.Sample(file=f"{n:02}.md", title=f"Sample {n}", language=language, text=text)


def brand_file(slug: str = "acme", **changes: object) -> brand.BrandFile:
    data: dict = {
        "slug": slug,
        "name": "Acme Foods",
        "site": "https://acme.test/blog",
        "audience": "home cooks",
        "products": [{"id": "sattu", "name": "Acme Sattu", "description": "roasted gram"}],
        "claims": [
            {
                "id": "protein-source",
                "text": "A source of protein",
                "kind": "nutrition",
                "products": ["sattu"],
                "evidence": [{"type": "lab-report", "ref": "lab.pdf"}],
            }
        ],
        "defaults": {
            "categories": ["Recipes"],
            "cta": {"text": "Try Acme Sattu", "url": "https://acme.test/sattu"},
        },
        "images": {"colours": ["brown"], "mood": "homely", "people": "none"},
    }
    return brand.BrandFile.model_validate(data | changes)


def guide(samples: list[voice.Sample], **changes: object) -> voice.Guide:
    data: dict = {
        "reviewed": True,
        "drafted_by": "person",
        "drafted_from": voice.digest(samples),
        "summary": "Warm and practical.",
        "tone": ["warm", "practical"],
        "reader": "you, like a friend",
        "sentences": "short",
        "dos": ["opens in the kitchen"],
        "donts": ["no hype"],
    }
    return voice.Guide.model_validate(data | changes)


def profile(slug: str = "acme", **changes: object) -> brand.Profile:
    """A checked profile, as `brand setup` saves it."""
    samples = [sample(1), sample(2), sample(3, "hinglish")]
    built, _ = brand.build(brand_file(slug, **changes), samples, guide(samples))
    return built


def fake_gateway(
    requests: list[dict],
    *,
    status: int = 200,
    model: str = "llama3.2:latest",
    content: str = "ok",
) -> AsyncOpenAI:
    """An openai client whose gateway replies CONTENT (or STATUS with an error envelope), with
    the gateway's headers, and keeps each request body in REQUESTS."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        headers = {"x-request-id": f"req-{len(requests)}", "x-gateway-cache": "miss"}
        if status != 200:
            error = {"message": "upstream down", "type": "api_error", "param": None, "code": None}
            return httpx.Response(status, json={"error": error}, headers=headers)
        reply = {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 0,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
        }
        return httpx.Response(200, json=reply, headers=headers)

    return AsyncOpenAI(
        base_url="http://gateway.test/v1",
        api_key="test-key",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
