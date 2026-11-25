"""Fakes the tests share."""

import json
from collections.abc import Callable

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
    reply: Callable[[dict], str] | None = None,
) -> AsyncOpenAI:
    """An openai client whose gateway replies CONTENT, or what REPLY makes of the request body
    (or STATUS with an error envelope), with the gateway's headers, and keeps each request
    body in REQUESTS."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        headers = {"x-request-id": f"req-{len(requests)}", "x-gateway-cache": "miss"}
        if status != 200:
            error = {"message": "upstream down", "type": "api_error", "param": None, "code": None}
            return httpx.Response(status, json={"error": error}, headers=headers)
        completion = {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 0,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": content if reply is None else reply(body),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
        }
        return httpx.Response(200, json=completion, headers=headers)

    return AsyncOpenAI(
        base_url="http://gateway.test/v1",
        api_key="test-key",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


PARAGRAPHS = [
    "Sattu is flour made from roasted gram, ground after the grains are dry roasted in sand."
    " Families in Bihar and eastern Uttar Pradesh have made it for generations.",
    "Stirred into cold water with a pinch of salt, roasted cumin and lemon, it becomes a"
    " filling drink for hot afternoons. Some people add jaggery instead of salt.",
    "It keeps for months in a dry jar, which is why travellers and farm workers carried it."
    " Cooks also knead it with spices and onion to stuff parathas and litti.",
]


def article(*paragraphs: str, head: str = "", hidden: str = "") -> bytes:
    """An HTML page with a menu, an article and a footer, as a site serves one."""
    body = "".join(f"<p>{p}</p>" for p in paragraphs or PARAGRAPHS)
    return (
        "<!doctype html><html><head><title>Sattu: a summer staple</title>"
        '<meta property="article:published_time" content="2024-05-01">'
        f"{head}</head><body><nav><a href='/'>Home</a><a href='/shop'>Shop</a></nav>"
        f"<article><h1>Sattu: a summer staple</h1>{body}{hidden}</article>"
        "<footer>Copyright Example Foods</footer></body></html>"
    ).encode()


def pdf(*pages: str) -> bytes:
    """A minimal PDF with one line of text on each page."""
    first = 4  # objects 1-3: catalog, pages, font; then a page and its content for each page
    kids = " ".join(f"{first + 2 * i} 0 R" for i in range(len(pages)))
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
            f" /Resources << /Font << /F1 3 0 R >> >> /Contents {first + 2 * i + 1} 0 R >>"
        )
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for n, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{obj}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010} 00000 n \n" for o in offsets).encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return out


def searxng(urls: list[str]) -> dict:
    """SearXNG's JSON for a search that found URLS, in that order."""
    results = [
        {"url": u, "title": f"Result {i}", "content": f"About <b>sattu</b> {i}", "engines": ["x"]}
        for i, u in enumerate(urls, 1)
    ]
    return {"query": "q", "results": results, "unresponsive_engines": []}
