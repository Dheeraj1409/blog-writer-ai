"""Fakes the tests share."""

import email
import itertools
import json
import re
from collections.abc import Callable
from urllib.parse import parse_qs

import httpx2 as httpx  # the HTTP library the openai SDK runs on
from openai import AsyncOpenAI

from blogwriter import brand, claimcheck, voice, wordpress
from blogwriter import brief as briefs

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
    code: str | None = None,
    model: str = "llama3.2:latest",
    content: str = "ok",
    reply: Callable[[dict], str] | None = None,
    break_stream: bool = False,
    cache: str = "miss",
) -> AsyncOpenAI:
    """An openai client whose gateway replies CONTENT, or what REPLY makes of the request body
    (or STATUS with an error envelope, its CODE: budget_exceeded comes with the gateway's
    x-should-retry: false), with the gateway's headers (x-gateway-cache: CACHE), and keeps each
    request body in REQUESTS. A streamed request gets the reply as server-sent events, a few
    characters a chunk, usage in the last; BREAK_STREAM: an error event halfway instead."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        headers = {"x-request-id": f"req-{len(requests)}", "x-gateway-cache": cache}
        if status != 200:
            message = "the app's monthly budget is spent" if code else "upstream down"
            error = {"message": message, "type": "api_error", "param": None, "code": code}
            if code == "budget_exceeded":
                headers["x-should-retry"] = "false"
            return httpx.Response(status, json={"error": error}, headers=headers)
        if body.get("stream"):
            text = content if reply is None else reply(body)
            events = _events(text, model, break_stream)
            headers["content-type"] = "text/event-stream"
            return httpx.Response(200, content=events.encode(), headers=headers)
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


def _events(text: str, model: str, broken: bool) -> str:
    """TEXT as a gateway streams it: chunks of 7 characters, then usage, then [DONE]."""

    def chunk(delta: dict, finish: str | None = None, usage: dict | None = None) -> str:
        choices = [] if usage else [{"index": 0, "delta": delta, "finish_reason": finish}]
        data = {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": model,
            "choices": choices,
            "usage": usage,
        }
        return f"data: {json.dumps(data)}\n\n"

    pieces = [text[i : i + 7] for i in range(0, len(text), 7)] or [""]
    out = [chunk({"role": "assistant", "content": ""})]
    for i, piece in enumerate(pieces):
        if broken and i == len(pieces) // 2:
            error = {"message": "upstream down mid-stream", "type": "api_error"}
            return "".join(out) + f"data: {json.dumps({'error': error})}\n\n"
        out.append(chunk({"content": piece}))
    out.append(chunk({}, "stop"))
    out.append(chunk({}, usage={"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13}))
    return "".join(out) + "data: [DONE]\n\n"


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


# A brief, for the stages after research: three sources (two tier 1), eight facts, seven
# questions: answered and not, from the search box and the model's, one about a disease.
POINTS = [
    "sattu is roasted gram flour",  # f1
    "sattu had a low glycemic index in a small study",  # f2
    "sattu gives 20.6 g of protein per 100 g",  # f3
    "sattu sharbat is sattu, water, lemon and salt",  # f4
    "families in Bihar drink it in summer",  # f5
    "roasting lowers its moisture",  # f6
    "it keeps for months in a dry jar",  # f7
    "it is kneaded into litti and parathas",  # f8
]
FACT_SOURCES = ["s1", "s2", "s1", "s3", "s3", "s1", "s2", "s3"]


def brief(**changes: object) -> briefs.Brief:
    tiers = {"s1": 1, "s2": 1, "s3": 3}
    sources = [
        briefs.Source(
            id=s, page_id=n, url=f"https://site{n}.test/sattu", title=f"Page {n}", site=None,
            source="government" if tier == 1 else "other", tier=tier, published=None,
            format="html", sha256="0" * 64,
            facts=[f"f{i}" for i, src in enumerate(FACT_SOURCES, 1) if src == s],
        )
        for n, (s, tier) in enumerate(tiers.items(), 1)
    ]  # fmt: skip
    facts = [
        briefs.Fact(
            id=f"f{i}", source=src, page_id=int(src[1:]), start=0, end=len(point),
            quote=point.capitalize() + ".", link=f"https://site{src[1:]}.test/sattu",
            point=point,
        )
        for i, (point, src) in enumerate(zip(POINTS, FACT_SOURCES, strict=True), 1)
    ]  # fmt: skip
    q = briefs.Question
    questions = [
        q(id="q1", text="What is sattu made of?", origin="autocomplete", facts=["f1"]),
        q(id="q2", text="Is sattu good for diabetics?", origin="autocomplete", risky=True,
          facts=["f2"]),
        q(id="q3", text="How much protein does sattu have?", origin="model", facts=["f3"]),
        q(id="q4", text="Can we eat sattu at night?", origin="autocomplete"),  # unanswered
        q(id="q5", text="How to make sattu drink?", origin="autocomplete",
          facts=["f4", "f5", "f6", "f7"]),
        q(id="q6", text="What dishes use sattu?", origin="model", facts=["f8"]),
        q(id="q7", text="Why is sattu roasted?", origin="model", facts=["f6"]),
    ]  # fmt: skip
    data = {
        "topic": "Sattu for summer: benefits and 5 recipes",
        "language": "en",
        "audience": "home cooks",
        "target_words": 1500,
        "main_keyword": "sattu for summer",
        "subject": ["sattu", "roasted gram flour"],
        "keywords": [briefs.Keyword(text=f"sattu {i}", origin="autocomplete") for i in range(5)],
        "questions": questions,
        "competitors": [],
        "gaps": briefs.Gaps(other=["how to store sattu"]),
        "sources": sources,
        "facts": facts,
        "angle": "A cook's guide to sattu in the hot months, built on ICMR-NIN's numbers.",
        "notes": [],
        "usage": briefs.Usage(searches=5, pages_read=6, pages_failed=0, pages_skipped=0),
    }
    return briefs.Brief.model_validate(data | changes)


def checker(body: dict) -> str:
    """A fact-checker: a sentence sharing 4 words in a row with a line is supported by it, any
    other is not a fact. A claim-checker's call goes to claimchecker()."""
    if body["messages"][0]["content"] == claimcheck.CLAIMCHECK_SYSTEM:
        return claimchecker(body)
    user = body["messages"][1]["content"]
    sentences = re.findall(r"^(\d+): (.*)$", user, re.M)
    lines = re.findall(r"^(e\d+): (.*)$", user, re.M)
    verdicts = []
    for n, text in sentences:
        runs = _runs(text)
        found = [e for e, quote in lines if runs & _runs(quote)]
        verdicts.append(
            {
                "n": int(n),
                "verdict": "supported" if found else "not_a_fact",
                "lines": found[:1],
                "missing": "",
            }
        )
    return json.dumps({"sentences": verdicts})


# What the fake claim-checker flags: a word -> its rule and a safer wording.
CLAIM_WORDS = {
    "immun": ("health", "Many families drink sattu in the hot months."),
    "cure": ("disease", "Many families drink sattu in the hot months."),
}


def claimchecker(body: dict) -> str:
    """A claim-checker: a sentence with one of CLAIM_WORDS breaks its rule; any other, none."""
    user = body["messages"][1]["content"]
    out = []
    for n, text in re.findall(r"^(\d+): (.*)$", user, re.M):
        hit = next((w for w in CLAIM_WORDS if w in text.lower()), None)
        rule, rewrite = CLAIM_WORDS[hit] if hit else ("none", "")
        out.append({"n": int(n), "rule": rule, "reason": hit or "", "rewrite": rewrite})
    return json.dumps({"sentences": out})


def pictures(body: dict) -> str:
    """The pictures' words: alt text "Sattu: <what it shows>", caption the same with "Seen
    here:" in front."""
    user = body["messages"][1]["content"]
    out = [
        {"n": int(n), "alt": f"Sattu: {shows}", "caption": f"Seen here: {shows}"}
        for n, shows in re.findall(r"^(\d+)\. .*? Shows: (.*)$", user, re.M)
    ]
    return json.dumps({"pictures": out})


def _runs(text: str) -> set[tuple[str, ...]]:
    words = re.findall(r"\w+", text.lower())
    return {tuple(words[i : i + 4]) for i in range(len(words) - 3)}


def judge(body: dict) -> str:
    """The voice-match judge: one share worse for each "!" in the post (a voice the brand never
    shouts in), from "none" (5) to "all" (1); the post's first sentence as unlike the brand, its
    second as the most like it, and a quote the post doesn't have, which code should drop."""
    user = body["messages"][1]["content"]
    post = re.search(r"^PAGE START (\w+) id=post .*?\n(.*)\nPAGE END \1$", user, re.M | re.S)
    text = post.group(2) if post else ""
    sentences = re.findall(r"[^.!?\n#][^.!?\n]*[.!?]", text)
    unlike = [{"quote": s.strip(), "why": "plain"} for s in sentences[:1]]
    unlike.append({"quote": "A sentence the post never had.", "why": "made up"})
    like = [{"quote": s.strip(), "why": "warm"} for s in sentences[1:2]]
    share = ["none", "a few", "about half", "most", "all"][min(4, text.count("!"))]
    return json.dumps(
        {"samples_voice": "warm", "post_voice": "plain", "unlike": unlike, "like": like,
         "share": share}
    )  # fmt: skip


# WordPress

LIVE_POSTS = [
    {"title": "Sattu &amp; jaggery laddoos", "link": "https://acme.test/blog/sattu-laddoos"},
    {"title": "Three sattu parathas", "link": "https://acme.test/blog/sattu-parathas"},
    {"title": "Mango lassi", "link": "https://acme.test/blog/mango-lassi"},
]
_STOPWORDS = {"for", "the", "a", "an", "of", "to", "in", "is", "how", "with"}


class WordPress:
    """WordPress's REST API, in memory: an account, terms, the media library, posts, and the
    brand's live posts. FAIL queues what goes wrong per (method, path): a status to answer with,
    or "lost": WordPress does the work, and the reply never comes."""

    def __init__(
        self,
        *,
        roles: tuple[str, ...] = ("author",),
        meta_fields: tuple[str, ...] = wordpress.SEO_DESCRIPTION + wordpress.SEO_KEYWORD,
        categories: tuple[str, ...] = ("Recipes",),
        tags: tuple[str, ...] = (),
        live: list[dict] | None = None,
    ) -> None:
        self.ids = itertools.count(100)
        self.roles = roles
        self.meta_fields = set(meta_fields)
        self.terms = {
            "categories": {name: next(self.ids) for name in categories},
            "tags": {name: next(self.ids) for name in tags},
        }
        self.media: dict[int, dict] = {}
        self.posts: dict[int, dict] = {}
        self.live = [
            {"id": next(self.ids), "title": {"rendered": p["title"]}, "link": p["link"]}
            for p in (LIVE_POSTS if live is None else live)
        ]
        self.requests: list[tuple[str, str]] = []
        self.fail: dict[tuple[str, str], list[int | str]] = {}

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path.removeprefix("/wp-json/wp/v2")
        self.requests.append((method, path))
        queued = self.fail.get((method, path))
        failure = queued.pop(0) if queued else None
        if isinstance(failure, int):
            return httpx.Response(
                failure, json={"code": "fake_error", "message": "<b>it</b> broke"}
            )
        response = self.route(method, path, request)
        if failure == "lost":
            raise httpx.ReadTimeout("the reply never came", request=request)
        return response

    def route(self, method: str, path: str, request: httpx.Request) -> httpx.Response:
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        match method, path.split("/")[1:]:
            case "GET", ["users", "me"]:
                caps = {"upload_files": True, "edit_posts": True}
                if "administrator" in self.roles:
                    caps["manage_options"] = True
                return httpx.Response(
                    200, json={"id": 2, "name": "blogwriter", "roles": list(self.roles),
                               "capabilities": caps},
                )  # fmt: skip
            case "OPTIONS", ["posts"]:
                meta = {f: {"type": "string"} for f in self.meta_fields}
                return httpx.Response(
                    200, json={"schema": {"properties": {"meta": {"properties": meta}}}}
                )
            case "GET", [("categories" | "tags") as taxonomy]:
                found = [
                    {"id": i, "name": n.replace("&", "&amp;")}
                    for n, i in self.terms[taxonomy].items()
                    if q.get("search", "").lower() in n.lower()
                ]
                return httpx.Response(200, json=found)
            case "GET", ["media"]:
                found = [m for m in self.media.values() if _matches(q.get("search", ""), m)]
                return httpx.Response(200, json=found)
            case "POST", ["media"]:
                fields, file_name, data = _form(request)
                i = next(self.ids)
                name = file_name
                taken = {m["source_url"].rsplit("/", 1)[1] for m in self.media.values()}
                n = 1
                while name in taken:
                    name, n = file_name.replace(".jpg", f"-{n}.jpg"), n + 1
                self.media[i] = {
                    "id": i,
                    "source_url": f"http://localhost:8090/wp-content/uploads/2026/12/{name}",
                    "title": {"raw": fields.get("title", "")},
                    "alt_text": fields.get("alt_text", ""),
                    "caption": {"raw": fields.get("caption", "")},
                    "description": {"raw": fields.get("description", "")},
                    "bytes": len(data),
                }
                return httpx.Response(201, json=self.media[i])
            case "DELETE", ["media", i]:
                if int(i) not in self.media:
                    return httpx.Response(404, json={"code": "rest_post_invalid_id"})
                return httpx.Response(
                    200, json={"deleted": True, "previous": self.media.pop(int(i))}
                )
            case "GET", ["posts"] if q.get("status") == "publish":
                words = [w for w in q.get("search", "").lower().split() if w not in _STOPWORDS]
                found = [
                    p for p in self.live if all(w in p["title"]["rendered"].lower() for w in words)
                ]
                return httpx.Response(200, json=found[: int(q.get("per_page", 10))])
            case "GET", ["posts"]:
                found = [p for p in self.posts.values() if _matches(q.get("search", ""), p)]
                return httpx.Response(200, json=found)
            case "POST", ["posts"]:
                body = json.loads(request.content)
                i = next(self.ids)
                self.posts[i] = {
                    "id": i,
                    "status": body["status"],
                    "link": f"http://localhost:8090/?p={i}",
                    "title": {"raw": body["title"]},
                    "content": {"raw": body["content"]},
                    "excerpt": {"raw": body["excerpt"]},
                    "slug": body["slug"],
                    "featured_media": body.get("featured_media", 0),
                    "categories": body["categories"],
                    "tags": body["tags"],
                    # WordPress keeps the fields registered for the REST API, and drops the rest.
                    "meta": {k: v for k, v in body["meta"].items() if k in self.meta_fields},
                }
                return httpx.Response(201, json=self.posts[i])
        return httpx.Response(404, json={"code": "rest_no_route", "message": "No route"})


def _matches(search: str, item: dict) -> bool:
    text = " ".join(
        wordpress.raw(item, f) for f in ("title", "caption", "description", "content", "excerpt")
    ).lower()
    return all(w in text for w in search.lower().split())


def _form(request: httpx.Request) -> tuple[dict[str, str], str, bytes]:
    """A multipart/form-data body's fields, and its file's name and bytes."""
    head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = email.message_from_bytes(head + request.content)
    fields, file_name, data = {}, "", b""
    for part in message.get_payload():
        name = part.get_param("name", header="content-disposition")
        if part.get_filename():
            file_name, data = part.get_filename(), part.get_payload(decode=True)
        else:
            fields[name] = part.get_payload(decode=True).decode()
    return fields, file_name, data
