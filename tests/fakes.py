"""Fakes the tests share."""

import json

import httpx2 as httpx  # the HTTP library the openai SDK runs on
from openai import AsyncOpenAI


def fake_gateway(
    requests: list[dict], *, status: int = 200, model: str = "llama3.2:latest"
) -> AsyncOpenAI:
    """An openai client whose gateway replies "ok" (or STATUS with an error envelope), with the
    gateway's headers, and keeps each request body in REQUESTS."""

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
                    "message": {"role": "assistant", "content": "ok"},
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
