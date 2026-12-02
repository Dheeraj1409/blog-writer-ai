"""Images (F6): the cover and the 2-4 pictures the approved outline places, made by an image
model, each with alt text, a caption and a file name that has the main keyword.

- Code writes every image prompt: the picture idea the person approved with the outline, the
  brand's style (mood, colours, people) and the spec's rules (no text, no faces, no logos or
  packaging), in every prompt. No model rewrites an approved idea. The brand's and its products'
  names come out of the idea: an image model asked for "NisargSattva sattu" draws a pack with
  garbled letters, and a picture of generic sattu isn't the brand's product. The subject gets its
  other name from brand.yaml: an image model doesn't know sattu, it knows roasted gram flour.
- Each picture gets image_options options (the spec: 3, for the person to pick from), fewer if
  the post's image budget can't pay for them, or what its and the month's cost caps leave
  (costs.py). The cost is counted before anything is spent.
- The images are made beside the writer (pipeline.draft): they need only the approved outline,
  and the image provider isn't the local model the writer waits on. Each call's images are saved
  with a hash of what was asked, so a stage that runs again never pays for an image twice.
- Code sizes each image for the blog: the cover to 16:9 at 1200x675, the pictures in the post
  to 3:2 at 1200x800, as JPEG (every WordPress host can make its thumbnails from one).
- One model call, after the writer's, writes every picture's alt text and caption in the post's
  language (on a local CPU model a call beside the writer's would only queue behind them). Code
  checks both: a claim rule, a number, an avoid word, the brand's name, people the brand's
  pictures don't show, or Devanagari letters, and that text gives way to the idea the person
  approved. A caption is post text the claim-
  checker never reads, so it may describe a picture and nothing more.
- The person picks an option per picture before the final approval (`post pick`); until then a
  picture shows its first option.

What code can't check: whether an image breaks a rule anyway (image models draw letters when told
not to). No vision model is in reach (the gateway takes text only), so the person's pick is the
check, as the spec's risk table has it ("generate 3 options per slot and let the user pick")."""

import asyncio
import base64
import hashlib
import io
import json
import math
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import httpx2 as httpx
import openai
import psycopg
from openai import AsyncOpenAI
from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict

from blogwriter import brand, claims, gateway, jobs, outline, writer
from blogwriter import brief as briefs
from blogwriter.config import Settings

IMAGES_VERSION = "1"  # the image prompt's template
WORDS_VERSION = "1"  # the alt text and captions call
COVER_SIZE = (1200, 675)  # 16:9, a common featured-image size; themes crop their own from it
PICTURE_SIZE = (1200, 800)  # 3:2, the shape of the 1536x1024 asked for
JPEG_QUALITY = 85
MAX_ALT = 125  # screen readers read alt text in one go; longer belongs in the text
MAX_CAPTION = 100
FILE_WORDS = 4  # words of the idea in a picture's file name, after the keyword
MAX_STEM = 70
MAX_DOWNLOAD = 20 * 1024 * 1024  # a provider that answers with a URL: the image, at most

Kind = Literal["cover", "picture"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Slot(_Model):
    """A picture the approved outline asks for."""

    key: str  # cover, or the section it follows as the writer names it: section-3
    kind: Kind
    idea: str  # what it shows, as the person approved it
    heading: str | None = None  # the section's
    size: tuple[int, int]
    prompt: str
    file_name: str


class Option(_Model):
    n: int
    image_id: int
    width: int
    height: int
    kb: int
    sha256: str
    cost_usd: float | None = None  # None: free (placeholder)


class Picture(Slot):
    alt: str
    caption: str
    asked: int  # options asked for (0: the budget couldn't pay for one)
    options: list[Option] = []
    chosen: int | None = None  # the option shown: the person's pick, else the first
    picked_by: Literal["code", "person"] | None = None
    error: str | None = None  # why it has fewer options than asked
    repairs: list[str] = []  # what code changed in the model's alt text and caption

    @property
    def image(self) -> Option | None:
        return next((o for o in self.options if o.n == self.chosen), None)


class Pictures(_Model):
    """What the draft stage made for the pictures, beside the draft."""

    version: str  # IMAGES_VERSION
    provider: str
    model: str
    placeholder: bool  # drawn here, not made by an image model: not for publishing
    budget_usd: float | None  # None: free
    cost_usd: float  # of every image made for the post, every run
    main_keyword: str  # every file name starts with its slug
    pictures: list[Picture]
    words_by: Literal["model", "code"]  # code: the reply had no usable alt text or captions
    notes: list[str]  # for the person

    @property
    def cover(self) -> Picture | None:
        return next((p for p in self.pictures if p.kind == "cover"), None)

    @property
    def inline(self) -> list[Picture]:
        return [p for p in self.pictures if p.kind == "picture"]


# The pictures and their prompts

PEOPLE = {
    "none": "No people and no hands.",
    "hands": "Hands may appear, and nothing more of a person: no faces.",
    "people": "People may appear, but no one recognisable: no real person, no celebrity.",
}
RULES = (
    "No text anywhere in the picture: no letters, numbers, words, signs or labels. No logos or"
    " brand names. No packets, packaging, boxes or jars with labels."
)
_STOP = {
    "a", "an", "the", "of", "with", "and", "on", "in", "into", "for", "to", "at", "by", "from",
    "its", "their", "some", "beside", "next", "over", "under", "near",
}  # fmt: skip


def slots(made: outline.Outline, research: briefs.Brief, profile: brand.Profile) -> list[Slot]:
    """The cover, then each section's picture, in reading order."""
    keyword = outline.slugify(research.main_keyword)
    wanted: list[tuple[str, Kind, str, str | None]] = [("cover", "cover", made.cover, None)]
    wanted += [
        (f"section-{i}", "picture", s.picture, s.heading)
        for i, s in enumerate(made.sections, 1)
        if s.picture
    ]
    taken: set[str] = set()
    return [
        Slot(
            key=key,
            kind=kind,
            idea=idea,
            heading=heading,
            size=COVER_SIZE if kind == "cover" else PICTURE_SIZE,
            prompt=prompt(idea, kind, research, profile),
            file_name=file_name(keyword, kind, idea, taken),
        )
        for key, kind, idea, heading in wanted
    ]


def prompt(idea: str, kind: Kind, research: briefs.Brief, profile: brand.Profile) -> str:
    """What the image model is asked: the idea without the brand's names, the subject's other
    name, the brand's style, the rules."""
    subject = research.subject[0] if research.subject else research.main_keyword
    other = profile.names.get(subject.lower(), [])
    style = profile.images
    lines = [
        f"A realistic photograph for a food blog post about {subject}.",
        f"It shows: {without_brand(idea, profile)}.",
        *([f"{subject[:1].upper()}{subject[1:]} is {other[0]}."] if other else []),
        f"Mood: {style.mood}. Colours: {', '.join(style.colours)}.",
        PEOPLE[style.people],
        "A wide landscape picture with room around the subject, as a title may sit over it."
        if kind == "cover"
        else "A landscape picture.",
        RULES,
    ]
    return "\n".join(lines)


def without_brand(text: str, profile: brand.Profile) -> str:
    """TEXT with each product's name as the brand's words leave it ("NisargSattva Multigrain
    Sattu" -> "Multigrain Sattu"), and the brand's name taken out."""
    brand_words = {w.lower() for w in re.findall(r"\w+", profile.name)}
    for product in sorted(profile.products, key=lambda p: len(p.name), reverse=True):
        generic = " ".join(w for w in product.name.split() if w.lower() not in brand_words)
        text = re.sub(rf"(?<!\w){re.escape(product.name)}(?!\w)", generic, text, flags=re.I)
    text = re.sub(rf"(?<!\w){re.escape(profile.name)}(?:'s)?(?!\w)", "", text, flags=re.I)
    return " ".join(text.split()).strip(" ,.;:")


def file_name(keyword: str, kind: Kind, idea: str, taken: set[str]) -> str:
    """The keyword's slug, then the cover or the idea's first words (the keyword's own left out):
    sattu-for-summer-steel-glass-sharbat-mint.jpg. Unique within the post."""
    if kind == "cover":
        stem = f"{keyword}-cover"
    else:
        known = set(keyword.split("-"))
        words = [
            w for w in re.findall(r"[a-z0-9]+", idea.lower()) if w not in _STOP and w not in known
        ]
        stem = "-".join([keyword, *words[:FILE_WORDS]])
    if len(stem) > MAX_STEM:
        stem = stem[: MAX_STEM + 1].rsplit("-", 1)[0]
    name, i = stem, 2
    while name in taken:
        name, i = f"{stem}-{i}", i + 1
    taken.add(name)
    return f"{name}.jpg"


def options_for(
    pictures: int, wanted: int, price: float | None, left: float
) -> tuple[list[int], str | None]:
    """Options for each of PICTURES pictures, the cover first, and a note if fewer than WANTED:
    WANTED each if LEFT pays for them at PRICE, else as many each as it pays for, else one each
    for as many pictures as it pays for."""
    if not pictures or not price:
        return [wanted] * pictures, None
    can = max(0, math.floor(left / price + 1e-9))
    if can >= pictures * wanted:
        return [wanted] * pictures, None
    money = f"${max(left, 0):.2f} left at ${price} an image"
    if can >= pictures:
        each = can // pictures
        return [each] * pictures, f"{each} options a picture, not {wanted}: the budget has {money}"
    return [1] * can + [0] * (pictures - can), (
        f"the image budget pays for {can} of {pictures} pictures ({money})"
    )


# Making them


@dataclass
class Made:
    """A picture's images, before its words."""

    slot: Slot
    asked: int
    options: list[Option]
    error: str | None = None


@dataclass
class Making:
    made: list[Made]
    cost_usd: float
    notes: list[str]


def make_client(settings: Settings) -> AsyncOpenAI | None:
    """The image provider's client; None for placeholders."""
    if settings.image_provider == "placeholder":
        return None
    assert settings.image_api_key is not None  # Settings requires one for a provider
    return AsyncOpenAI(
        base_url=settings.image_url,
        api_key=settings.image_api_key.get_secret_value(),
        max_retries=2,
        timeout=settings.image_timeout_s,
    )


async def make(
    ctx: jobs.StageContext, made: outline.Outline, research: briefs.Brief, profile: brand.Profile
) -> Making:
    """Each picture's images: the ones an earlier run saved, else new ones, within the budget.
    A picture the provider refused (its safety system, a parameter it doesn't take) has its
    reason and no images, and the post moves on. A key or a model it refuses fails the stage
    (Permanent): no picture would fare better. Anything else (a rate limit, an outage) is
    raised for the stage to run again, after the writer's work is saved."""
    s = ctx.settings
    wanted = 1 if ctx.post.eval_run is not None else s.image_options  # eval posts aren't picked
    found = await _saved(ctx.conn, ctx.post.post_id)
    spent = sum(o.cost_usd or 0 for options in found.values() for o in options)
    todo: list[tuple[Slot, str]] = []
    out: dict[str, Made] = {}
    wanted_slots = slots(made, research, profile)
    for slot in wanted_slots:
        request = request_hash(s, slot.prompt)
        if (slot.key, request) in found:
            options = found[slot.key, request]
            out[slot.key] = Made(slot, len(options), options)
        else:
            todo.append((slot, request))
    price = s.image_price_usd if s.image_provider != "placeholder" else None
    left = s.image_budget_usd - spent
    if price and todo:  # what the post's and the month's caps leave too (OverBudget if nothing)
        left = min(left, (await ctx.within_budget()).left)
    counts, note = options_for(len(todo), wanted, price, left)
    notes = [note] if note else []
    client = make_client(s)
    gate = asyncio.Semaphore(max(1, s.image_calls_at_once))

    failed = asyncio.Event()

    async def one(slot: Slot, request: str, n: int) -> Made:
        if n == 0:
            return Made(slot, 0, [], "not made: the image budget is spent")
        async with gate:
            # A call that failed frees its place before gather hears of it: the next one mustn't
            # start (and pay) only to be cancelled.
            if failed.is_set():
                raise asyncio.CancelledError
            try:
                return await _make(ctx, client, slot, request, n, price)
            except BaseException:
                failed.set()
                raise

    tasks = [
        asyncio.create_task(one(slot, request, n))
        for (slot, request), n in zip(todo, counts, strict=True)
    ]
    try:
        for m in await asyncio.gather(*tasks):
            out[m.slot.key] = m
    except BaseException:
        # The first failure stops the rest: gather alone would leave them running.
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        if client is not None:
            await client.close()
    # Every image the post has, this run's and earlier runs' (an outline edited since, say).
    reused = {o.image_id for options in found.values() for o in options}
    new = sum(o.cost_usd or 0 for m in out.values() for o in m.options if o.image_id not in reused)
    return Making([out[slot.key] for slot in wanted_slots], round(spent + new, 4), notes)


def request_hash(s: Settings, text: str) -> str:
    asked = [s.image_provider, s.image_model, s.image_size, s.image_quality, text]
    return hashlib.sha256(json.dumps(asked).encode()).hexdigest()[:16]


async def _saved(
    conn: psycopg.AsyncConnection, post_id: int
) -> dict[tuple[str, str], list[Option]]:
    cur = await conn.execute(
        "SELECT picture, request, option, image_id, width, height, length(bytes), sha256, cost_usd"
        " FROM images WHERE post_id = %s ORDER BY picture, request, option",
        (post_id,),
    )
    found: dict[tuple[str, str], list[Option]] = {}
    for picture, request, n, image_id, width, height, size, sha, cost in await cur.fetchall():
        found.setdefault((picture, request), []).append(
            Option(
                n=n, image_id=image_id, width=width, height=height, kb=size // 1024, sha256=sha,
                cost_usd=float(cost) if cost is not None else None,
            )
        )  # fmt: skip
    return found


async def _make(
    ctx: jobs.StageContext,
    client: AsyncOpenAI | None,
    slot: Slot,
    request: str,
    n: int,
    price: float | None,
) -> Made:
    s = ctx.settings
    start = time.perf_counter()
    request_id = None
    try:
        if client is None:
            raw, model = placeholder(slot.prompt, n, slot.size), "placeholder"
        else:
            raw, request_id = await generate(client, s, slot.prompt, n)
            model = s.image_model
    except (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError) as e:
        raise jobs.Permanent(f"the image provider refused the key or the model: {e}") from e
    except openai.BadRequestError as e:
        return Made(slot, n, [], f"the image provider refused it: {_said(e)}")
    ms = round((time.perf_counter() - start) * 1000)
    sized, broken = [], 0
    for data in raw[:n]:
        try:
            sized.append(fit(data, slot.size))
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
            broken += 1
    error = f"{broken} of the images sent couldn't be read" if broken else None
    if len(raw) < n:
        error = f"the provider sent {len(raw)} of {n} images"
    if not sized:
        return Made(slot, n, [], error or "no image came back")
    ids = await _insert(ctx, slot, request, sized, s.image_provider, model, request_id, price, ms)
    options = [
        Option(
            n=i, image_id=image_id, width=slot.size[0], height=slot.size[1],
            kb=len(data) // 1024, sha256=hashlib.sha256(data).hexdigest(), cost_usd=price,
        )
        for i, (image_id, data) in enumerate(zip(ids, sized, strict=True), 1)
    ]  # fmt: skip
    return Made(slot, n, options, error)


async def _insert(
    ctx: jobs.StageContext,
    slot: Slot,
    request: str,
    sized: list[bytes],
    provider: str,
    model: str,
    request_id: str | None,
    price: float | None,
    ms: int,
) -> list[int]:
    """One statement, so a picture's options are saved together or not at all, and only while
    this worker holds the post's lease (FOR SHARE: a takeover under way is waited for, and its
    new token then fails the check)."""
    post = ctx.post
    cur = await ctx.conn.execute(
        "INSERT INTO images (post_id, picture, request, option, provider, model, prompt,"
        " request_id, bytes, sha256, width, height, cost_usd, ms)"
        " SELECT p.post_id, %s::text, %s::text, u.option, %s::text, %s::text, %s::text,"
        " %s::text, u.bytes, u.sha256, %s::integer, %s::integer, %s::numeric, %s::integer"
        " FROM posts p, unnest(%s::smallint[], %s::bytea[], %s::text[]) AS u(option, bytes, sha256)"
        " WHERE p.post_id = %s AND p.lease_token = %s FOR SHARE OF p"
        " RETURNING image_id, option",
        (
            slot.key, request, provider, model, slot.prompt, request_id,
            slot.size[0], slot.size[1], price, ms,
            list(range(1, len(sized) + 1)), sized,
            [hashlib.sha256(d).hexdigest() for d in sized],
            post.post_id, post.lease_token,
        ),
    )  # fmt: skip
    rows = await cur.fetchall()
    if not rows:
        raise jobs.LeaseLost(post.post_id)
    return [image_id for image_id, _ in sorted(rows, key=lambda r: r[1])]


async def generate(
    client: AsyncOpenAI, s: Settings, text: str, n: int
) -> tuple[list[bytes], str | None]:
    """N images for TEXT from an OpenAI-compatible images API, as it sent them, and its request
    id. gpt-image models send base64; others may send a URL, which is fetched."""
    params: dict[str, Any] = {"model": s.image_model, "prompt": text, "n": n, "size": s.image_size}
    if s.image_quality:
        params["quality"] = s.image_quality
    raw = await client.images.with_raw_response.generate(**params)
    made = raw.parse()
    out: list[bytes] = []
    for item in made.data or []:
        if item.b64_json:
            out.append(base64.b64decode(item.b64_json))
        elif item.url:
            out.append(await _download(item.url, s.image_timeout_s))
    return out, raw.headers.get("x-request-id")


async def _download(url: str, seconds: float) -> bytes:
    if not url.startswith("https://"):
        raise httpx.HTTPError(f"the provider's image isn't at an https address: {url[:80]}")
    async with httpx.AsyncClient(timeout=seconds, follow_redirects=True) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data += chunk
                if len(data) > MAX_DOWNLOAD:
                    raise httpx.HTTPError(f"the provider's image is over {MAX_DOWNLOAD} bytes")
    return bytes(data)


def _said(e: openai.APIStatusError) -> str:
    body = e.body if isinstance(e.body, dict) else {}
    error = body.get("error", body) if isinstance(body, dict) else {}
    message = error.get("message") if isinstance(error, dict) else None
    return str(message or e)[:300]


def fit(data: bytes, size: tuple[int, int]) -> bytes:
    """DATA cropped to SIZE's shape around its centre, scaled to SIZE, as a JPEG with no
    metadata. Transparent parts go white."""
    with Image.open(io.BytesIO(data)) as im:
        im.load()
        if im.mode in ("RGBA", "LA", "P"):
            rgba = im.convert("RGBA")
            flat = Image.new("RGB", rgba.size, (255, 255, 255))
            flat.paste(rgba, mask=rgba.getchannel("A"))
        else:
            flat = im.convert("RGB")
    sized = ImageOps.fit(flat, size, method=Image.Resampling.LANCZOS)
    out = io.BytesIO()
    sized.save(out, "JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
    return out.getvalue()


# Warm pairs (top, bottom) for the placeholders: no text, no faces, so the rules hold for them too.
_WARM = [
    ((150, 108, 70), (236, 220, 192)),
    ((112, 84, 58), (214, 190, 150)),
    ((92, 118, 70), (228, 216, 182)),
    ((170, 122, 80), (244, 232, 210)),
]


def placeholder(text: str, n: int, size: tuple[int, int]) -> list[bytes]:
    """N plain cards for TEXT, as PNGs: a gradient and a bowl, different for each option and
    the same each time for the same prompt."""
    w, h = size
    out = []
    for i in range(n):
        seed = int(hashlib.sha256(f"{text}|{i}".encode()).hexdigest()[:8], 16)
        top, bottom = _WARM[seed % len(_WARM)]
        im = Image.new("RGB", (w, h))
        draw = ImageDraw.Draw(im)
        for y in range(h):
            t = y / max(h - 1, 1)
            colour = tuple(round(a + (b - a) * t) for a, b in zip(top, bottom, strict=True))
            draw.line([(0, y), (w, y)], fill=colour)
        cx, cy, r = w * (0.3 + (seed >> 8) % 40 / 100), h * 0.6, h * 0.2  # a bowl, off centre
        draw.ellipse([cx - 1.4 * r, cy - 0.4 * r, cx + 1.4 * r, cy + 0.6 * r], fill=top)
        draw.ellipse([cx - 1.2 * r, cy - 0.35 * r, cx + 1.2 * r, cy + 0.35 * r], fill=bottom)
        buffer = io.BytesIO()
        im.save(buffer, "PNG")
        out.append(buffer.getvalue())
    return out


# The words: alt text and captions

WORDS_SYSTEM = """\
You write the alt text and the caption for each picture in a blog post.
- alt: what the picture shows, for a reader who can't see it. One plain sentence under 125 \
characters. Don't start with "image of", "picture of" or "photo of". Use the post's main \
keyword where it fits.
- caption: one short line shown under the picture, under 100 characters, that ties the \
picture to its part of the post.
Write both in the post's language. Describe only what is seen: no numbers, no facts about \
health or nutrition, no claims about what the food does, no brand names."""

WORDS_SCHEMA = {
    "type": "object",
    "properties": {
        "pictures": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "alt": {"type": "string"},
                    "caption": {"type": "string"},
                },
                "required": ["n", "alt", "caption"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["pictures"],
    "additionalProperties": False,
}


def words_messages(
    found: Sequence[Slot], made: outline.Outline, research: briefs.Brief, profile: brand.Profile
) -> list[dict]:
    lines = [
        f"Language: {writer.LANGUAGES.get(research.language, research.language)}",
        f"Main keyword: {research.main_keyword}",
        f"Post title: {made.title}",
        "",
        "Pictures:",
    ]
    for n, slot in enumerate(found, 1):
        where = "The cover." if slot.kind == "cover" else f'After the section "{slot.heading}".'
        lines.append(f"{n}. {where} Shows: {without_brand(slot.idea, profile)}")
    numbers = ", ".join(str(n) for n in range(1, len(found) + 1))
    lines += ["", f"Give an alt and a caption for each picture: {numbers}."]
    return [
        {"role": "system", "content": WORDS_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]


async def describe(
    ctx: jobs.StageContext,
    making: Making,
    made: outline.Outline,
    research: briefs.Brief,
    profile: brand.Profile,
) -> Pictures:
    """The pictures with their alt text and captions: one call, saved as a step keyed by what it
    asks, and built on every run, so a fix to the code applies to a saved reply too."""
    found = [m.slot for m in making.made]
    messages = words_messages(found, made, research, profile)
    key = hashlib.sha256(json.dumps(messages).encode()).hexdigest()[:12]

    async def ask() -> dict:
        reply = await ctx.chat(
            messages,  # type: ignore[arg-type]
            role="planner",
            prompt="pictures",
            version=WORDS_VERSION,
            response_format=gateway.json_schema("pictures", WORDS_SCHEMA),
            max_tokens=80 * len(found) + 100,
        )
        return {"reply": reply.choices[0].message.content or "", "model": reply.model}

    saved = await ctx.step(f"pictures:{key}", ask)
    s = ctx.settings
    return assemble(making, saved["reply"], research, profile, s)


def assemble(
    making: Making, reply: str, research: briefs.Brief, profile: brand.Profile, s: Settings
) -> Pictures:
    by_n = _reply(reply)
    pictures = []
    for n, m in enumerate(making.made, 1):
        got = by_n.get(n, {})
        idea = m.slot.idea
        alt, fixed = word(got.get("alt", ""), idea, MAX_ALT, "alt", profile)
        caption, fixed_too = word(got.get("caption", ""), idea, MAX_CAPTION, "caption", profile)
        pictures.append(
            Picture(
                **m.slot.model_dump(),
                alt=alt,
                caption=caption,
                asked=m.asked,
                options=m.options,
                chosen=m.options[0].n if m.options else None,
                picked_by="code" if m.options else None,
                error=m.error,
                repairs=fixed + fixed_too,
            )
        )
    placeholder = s.image_provider == "placeholder"
    made = Pictures(
        version=IMAGES_VERSION,
        provider=s.image_provider,
        model="placeholder" if placeholder else s.image_model,
        placeholder=placeholder,
        budget_usd=None if placeholder else s.image_budget_usd,
        cost_usd=making.cost_usd,
        main_keyword=research.main_keyword,
        pictures=pictures,
        words_by="model" if by_n else "code",
        notes=making.notes,
    )
    return made.model_copy(update={"notes": [*making.notes, *notes(made, research)]})


def _reply(reply: str) -> dict[int, dict]:
    try:
        data = json.loads(reply)
    except json.JSONDecodeError:
        return {}
    items = data.get("pictures") if isinstance(data, dict) else None
    out: dict[int, dict] = {}
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and isinstance(item.get("n"), int):
            out.setdefault(item["n"], item)
    return out


_DESCRIBES = re.compile(r"^(?:an?\s+)?(?:image|picture|photo(?:graph)?)\s+(?:of|showing)\s+", re.I)
_DEVANAGARI = re.compile(r"[ऀ-ॿ]")


def word(text: Any, idea: str, limit: int, what: str, profile: brand.Profile) -> tuple[str, list]:
    """An alt text or caption as code lets it stand, and what code changed. One that breaks a
    rule gives way to IDEA, which the person approved."""
    text = " ".join(str(text or "").split()).strip().strip('"')
    repairs = []
    if m := _DESCRIBES.match(text):
        text = text[m.end() :]
        text = text[:1].upper() + text[1:]
        repairs.append(f"{what}: dropped '{m.group(0).strip()}'")
    why = "is empty" if not text else wrong(text, profile)
    if why:
        shown = f" ({text[:60]!r})" if text else ""
        return _cut(_sentence(without_brand(idea, profile)), limit), [
            f"{what}{shown} {why}: the approved idea instead"
        ]
    if len(text) > limit:
        text = _cut(text, limit)
        repairs.append(f"{what}: cut to {limit} characters")
    return text, repairs


def wrong(text: str, profile: brand.Profile) -> str | None:
    """Why TEXT can't stand under a picture: what a caption mustn't say, or a picture of a
    generic food mustn't name."""
    names = [profile.name, *(p.name for p in profile.products)]
    if flags := claims.rules([claims.Unit(1, "sentence", text)], profile.claims, names):
        return f"breaks a claim rule ({flags[0].rule}: {flags[0].reason})"
    if re.search(r"\d", text):
        return "has a number (a fact with no source)"
    for w in profile.words.avoid:
        if re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text, re.I):
            return f"has '{w}', on the avoid list"
    if any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text, re.I) for n in names):
        return "names the brand (the picture isn't its product)"
    people = profile.images.people
    if people != "people" and (m := outline.FACES.search(text) or outline.PEOPLE.search(text)):
        shows = "no people" if people == "none" else "hands only"
        return f"says '{m.group(0)}', and the brand's pictures show {shows}"
    if _DEVANAGARI.search(text):
        return "has Devanagari letters"
    return None


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit + 1].rsplit(" ", 1)[0].rstrip(" ,;:-")


def notes(made: Pictures, research: briefs.Brief) -> list[str]:
    """What the person should know before picking."""
    out = []
    if made.placeholder:
        out.append(
            "placeholder images: no image provider is set (IMAGE_PROVIDER); only a local"
            " WordPress takes them"
        )
    for p in made.pictures:
        if not p.options:
            out.append(f"{p.key}: no image ({p.error or 'not made'})")
        elif len(p.options) < p.asked or p.error:
            out.append(f"{p.key}: {len(p.options)} of {p.asked} options ({p.error})")
        if p.alt == p.caption:
            out.append(
                f"{p.key}: the alt text and the caption are the same; a screen reader says it twice"
            )
    seen: dict[str, str] = {}
    for p in made.pictures:
        idea = " ".join(p.idea.lower().split())
        if idea in seen:
            out.append(f"{seen[idea]} and {p.key} show the same thing ({p.idea})")
        seen.setdefault(idea, p.key)
    keyword = research.main_keyword
    if keyword and not any(outline.has_phrase(p.alt, keyword) for p in made.pictures):
        out.append(f"no alt text has the main keyword ({keyword})")
    out.append(
        "image models draw letters, faces and logos when told not to: check each option before"
        " picking (`blogwriter post pick`)"
    )
    return out


# The post's Markdown, and the person's picks

PLACE = re.compile(r"<!-- picture: .*? -->")


def place(markdown: str, made: Pictures) -> str:
    """MARKDOWN with each picture place (writer.render's, in the outline's order) showing its
    image, file name, alt text and caption. A place with no image stays as it is."""
    inline = iter(made.inline)

    def one(m: re.Match) -> str:
        p = next(inline, None)
        if p is None or p.image is None:
            return m.group(0)
        alt = re.sub(r"[\[\]]", "", p.alt)
        return f"![{alt}]({p.file_name})\n*{p.caption.replace('*', '')}*"

    return PLACE.sub(one, markdown)


async def picked(conn: psycopg.AsyncConnection, post_id: int, made: Pictures) -> Pictures:
    """MADE with the person's picks in place of code's first options."""
    cur = await conn.execute(
        "SELECT picture, image_id FROM image_picks WHERE post_id = %s", (post_id,)
    )
    picks = dict(await cur.fetchall())
    pictures = []
    for p in made.pictures:
        option = next((o for o in p.options if o.image_id == picks.get(p.key)), None)
        if option is not None:
            p = p.model_copy(update={"chosen": option.n, "picked_by": "person"})
        pictures.append(p)
    return made.model_copy(update={"pictures": pictures})


async def pick(
    conn: psycopg.AsyncConnection, post_id: int, made: Pictures, key: str, n: int
) -> Picture:
    """The person's pick of option N for picture KEY, while the post is drafted and not yet
    approved."""
    post = await jobs.get(conn, post_id)
    if post is None:
        raise ValueError(f"no post {post_id}")
    if post.stage not in ("score", "approve_final") or post.state in ("failed", "cancelled"):
        raise ValueError(
            f"post {post_id} is at {post.stage} ({post.state}): pictures are picked after the"
            " draft is made and before the final approval"
        )
    picture = next((p for p in made.pictures if p.key == key), None)
    if picture is None:
        raise ValueError(
            f"post {post_id} has no picture {key}: {', '.join(p.key for p in made.pictures)}"
        )
    option = next((o for o in picture.options if o.n == n), None)
    if option is None:
        have = ", ".join(str(o.n) for o in picture.options) or "none"
        raise ValueError(f"picture {key} has no option {n} (options: {have})")
    await conn.execute(
        "INSERT INTO image_picks (post_id, picture, image_id) VALUES (%s, %s, %s)"
        " ON CONFLICT (post_id, picture) DO UPDATE"
        " SET image_id = EXCLUDED.image_id, picked_at = now()",
        (post_id, key, option.image_id),
    )
    return picture.model_copy(update={"chosen": n, "picked_by": "person"})


async def image(conn: psycopg.AsyncConnection, image_id: int) -> bytes:
    cur = await conn.execute("SELECT bytes FROM images WHERE image_id = %s", (image_id,))
    row = await cur.fetchone()
    if row is None:
        raise LookupError(f"no image {image_id}")
    return bytes(row[0])
