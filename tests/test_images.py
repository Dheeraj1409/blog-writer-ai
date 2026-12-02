"""Images (F6): the pictures and their prompts (the rules in every prompt, the brand's names out,
the subject's other name in), file names, the budget, sizing, the alt text and captions code
lets stand, the draft stage making them beside the writer (placeholders; a provider that refuses
one picture, fails for a while, or refuses the key), a rerun that pays for nothing twice, and the
person's pick."""

import base64
import io
import json

import fakes
import httpx2 as httpx
import psycopg
import pytest
from openai import AsyncOpenAI
from PIL import Image
from pydantic import ValidationError
from test_writer import _at_draft, _outline, model

from blogwriter import cli, evals, gateway, images, jobs, outline, pipeline, worker
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio
# A worker that runs the draft stage only (`worker --stages draft`): these tests end where the
# post waits for its scorecard.
DRAFTING = {"draft": pipeline.draft}

PROFILE = fakes.profile(names={"sattu": ["roasted gram flour"]})


# The pictures and their prompts


def test_the_cover_comes_first_then_each_sections_picture_with_the_writers_key() -> None:
    found = images.slots(_outline(), fakes.brief(), PROFILE)
    assert [(s.key, s.kind, s.size) for s in found] == [
        ("cover", "cover", (1200, 675)),
        ("section-1", "picture", (1200, 800)),
        ("section-3", "picture", (1200, 800)),
    ]
    assert found[2].heading == "Sattu sharbat"
    assert [s.file_name for s in found] == [
        "sattu-for-summer-cover.jpg",
        "sattu-for-summer-steel-bowl-flour.jpg",
        "sattu-for-summer-glass-sharbat-lemon.jpg",
    ]


def test_every_prompt_has_the_rules_the_style_and_the_subjects_other_name() -> None:
    cover = images.slots(_outline(), fakes.brief(), PROFILE)[0]
    text = cover.prompt
    assert text.startswith("A realistic photograph for a food blog post about sattu.\n")
    assert "It shows: sattu sharbat on a clay table, morning light." in text
    assert "Sattu is roasted gram flour." in text  # an image model doesn't know sattu
    assert "Mood: homely. Colours: brown." in text
    assert images.PEOPLE["none"] in text and images.RULES in text
    assert "room around the subject" in text  # the cover: a title may sit over it
    hands = fakes.profile(images={"colours": ["beige"], "mood": "warm", "people": "hands"})
    picture = images.slots(_outline(), fakes.brief(), hands)[1].prompt
    assert "no faces" in picture and "room around" not in picture


def test_the_brands_names_come_out_of_an_idea() -> None:
    assert images.without_brand("a packet of Acme Sattu beside Acme Foods's jar", PROFILE) == (
        "a packet of Sattu beside jar"
    )
    assert images.without_brand("acme foods sattu in a glass.", PROFILE) == "sattu in a glass"


def test_file_names_stay_unique_and_short() -> None:
    taken: set[str] = set()
    first = images.file_name("sattu", "picture", "a glass of sharbat", taken)
    again = images.file_name("sattu", "picture", "the glass of sharbat", taken)
    assert (first, again) == ("sattu-glass-sharbat.jpg", "sattu-glass-sharbat-2.jpg")
    long = images.file_name("sattu-" * 20, "cover", "", set())
    assert len(long) <= images.MAX_STEM + 4 and not long.startswith("-")


def test_the_budget_cuts_options_before_pictures() -> None:
    assert images.options_for(3, 3, None, 0) == ([3, 3, 3], None)  # placeholders are free
    assert images.options_for(3, 3, 0.015, 0.35) == ([3, 3, 3], None)
    each, note = images.options_for(3, 3, 0.015, 0.1)
    assert each == [2, 2, 2] and note and note.startswith("2 options a picture, not 3")
    some, note = images.options_for(3, 3, 0.05, 0.1)
    assert some == [1, 1, 0] and note and "pays for 2 of 3 pictures" in note
    assert images.options_for(2, 3, 0.05, -0.2)[0] == [0, 0]


def test_an_image_is_cropped_to_its_shape_sized_and_saved_as_a_plain_jpeg() -> None:
    wide = _png((1536, 1024), mode="RGBA")
    data = images.fit(wide, images.COVER_SIZE)
    with Image.open(io.BytesIO(data)) as im:
        assert (im.format, im.size, im.mode) == ("JPEG", (1200, 675), "RGB")
        assert not im.info.get("exif")
        assert im.getpixel((5, 5)) > (240, 240, 240)  # transparent went white
    cards = images.placeholder("a bowl", 2, (300, 200))
    assert len(set(cards)) == 2 and cards == images.placeholder("a bowl", 2, (300, 200))


def _png(size: tuple[int, int], mode: str = "RGB") -> bytes:
    im = Image.new(mode, size, (200, 150, 100, 0) if mode == "RGBA" else (200, 150, 100))
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


# The words


def test_code_lets_a_plain_description_stand_and_cuts_a_long_one() -> None:
    idea = "a glass of sattu sharbat"
    assert images.word("Photo of a glass of sattu sharbat", idea, 125, "alt", PROFILE) == (
        "A glass of sattu sharbat",
        ["alt: dropped 'Photo of'"],
    )
    text, fixed = images.word("A clay table " * 20, idea, 40, "caption", PROFILE)
    assert len(text) <= 40 and fixed == ["caption: cut to 40 characters"]


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ("Sattu that boosts immunity", "breaks a claim rule (health"),
        ("A glass with 20 g of protein", "has a number"),
        ("A glass nestled on a clay table", "has 'nestled', on the avoid list"),
        ("Acme Sattu in a steel glass", "names the brand"),
        ("सत्तू का शरबत", "has Devanagari letters"),
        ("A woman stirring sattu", "says 'woman', and the brand's pictures show no people"),
        ("", "is empty"),
    ],
)
def test_words_that_break_a_rule_give_way_to_the_approved_idea(said: str, why: str) -> None:
    text, fixed = images.word(said, "a glass of Acme Sattu sharbat", 125, "caption", PROFILE)
    assert text == "A glass of Sattu sharbat"
    assert len(fixed) == 1 and why in fixed[0] and fixed[0].endswith("the approved idea instead")


def test_a_reply_with_no_words_falls_back_to_the_ideas_and_the_person_is_told() -> None:
    research = fakes.brief()
    making = images.Making(
        [images.Made(s, 3, []) for s in images.slots(_outline(), research, PROFILE)], 0.0, []
    )
    made = images.assemble(making, "not json", research, PROFILE, Settings(gateway_api_key="x"))  # pyright: ignore[reportArgumentType]
    assert made.words_by == "code" and made.placeholder
    cover = made.cover
    assert cover is not None and cover.alt == cover.caption == (
        "Sattu sharbat on a clay table, morning light"
    )
    assert made.notes[0].startswith("placeholder images")
    assert "cover: no image (not made)" in made.notes
    assert "cover: the alt text and the caption are the same; a screen reader says it twice" in (
        made.notes
    )
    assert "no alt text has the main keyword (sattu for summer)" in made.notes


def test_two_pictures_of_the_same_thing_are_noted_at_the_outline_and_again_here() -> None:
    research = fakes.brief()
    made = _outline().model_copy(update={"cover": "A steel bowl of sattu  flour"})
    _, notes = outline.review(made, research, PROFILE)
    assert "picture after 1: shows the same as the cover" in notes
    making = images.Making(
        [images.Made(s, 1, []) for s in images.slots(made, research, PROFILE)], 0.0, []
    )
    found = images.assemble(making, "", research, PROFILE, Settings(gateway_api_key="x"))  # pyright: ignore[reportArgumentType]
    assert "cover and section-1 show the same thing (a steel bowl of sattu flour)" in found.notes


def test_the_call_names_each_picture_and_where_it_goes() -> None:
    research = fakes.brief()
    found = images.slots(_outline(), research, PROFILE)
    system, user = images.words_messages(found, _outline(), research, PROFILE)
    assert system["content"] == images.WORDS_SYSTEM
    assert "1. The cover. Shows: sattu sharbat on a clay table, morning light" in user["content"]
    assert '3. After the section "Sattu sharbat". Shows: a glass of' in user["content"]
    assert user["content"].endswith("for each picture: 1, 2, 3.")


# The draft stage


async def test_the_draft_stage_makes_the_pictures_beside_the_writer(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path,
) -> None:
    requests: list[dict] = []
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=model)
    )
    post_id = await _at_draft(conn)
    await worker.run(settings, DRAFTING, drain=True)
    checked = await pipeline.drafted(conn, post_id)
    made = checked.pictures
    assert made is not None and made.placeholder and made.cost_usd == 0
    assert [(p.key, len(p.options), p.chosen, p.picked_by) for p in made.pictures] == [
        ("cover", 3, 1, "code"),
        ("section-1", 3, 1, "code"),
        ("section-3", 3, 1, "code"),
    ]
    assert made.words_by == "model"
    assert made.pictures[1].alt == "Sattu: a steel bowl of sattu flour"
    assert made.pictures[1].caption == "Seen here: a steel bowl of sattu flour"
    # The words' call came after the writer's and the checkers' last.
    asked = [r["messages"][0]["content"] == images.WORDS_SYSTEM for r in requests]
    assert asked.count(True) == 1 and asked[-1]
    cur = await conn.execute(
        "SELECT count(*), count(DISTINCT sha256), min(width), max(height) FROM images"
        " WHERE post_id = %s",
        (post_id,),
    )
    assert await cur.fetchone() == (9, 9, 1200, 800)

    # The post's Markdown with the pictures in their places.
    md = images.place(checked.draft.markdown, made)
    assert "![Sattu: a steel bowl of sattu flour](sattu-for-summer-steel-bowl-flour.jpg)" in md
    assert "*Seen here: a glass of sattu sharbat with lemon*" in md
    assert "<!-- picture:" not in md
    scores = evals.score_pictures(made)
    assert scores["checks"] == dict.fromkeys(evals.PICTURE_CHECKS, True) | {"provider": False}

    # The CLI: the pictures, each option saved to look at, a pick.
    assert await cli._images(conn, post_id, tmp_path) == 0
    out = capsys.readouterr().out
    assert "cover      sattu-for-summer-cover.jpg" in out
    assert "options: 1* 2 3" in out
    assert len(list(tmp_path.glob("sattu-for-summer-cover-option-*.jpg"))) == 3
    assert await cli._pick(conn, post_id, "section-3", 2) == 0
    assert "section-3: option 2" in capsys.readouterr().out
    picked = await images.picked(conn, post_id, made)
    assert [(p.chosen, p.picked_by) for p in picked.pictures] == [
        (1, "code"),
        (1, "code"),
        (2, "person"),
    ]
    with pytest.raises(ValueError, match="has no option 4"):
        await images.pick(conn, post_id, made, "cover", 4)
    with pytest.raises(ValueError, match="no picture section-2"):
        await images.pick(conn, post_id, made, "section-2", 1)

    # The stage again: every image is found, nothing is made twice.
    await _again(conn, post_id)
    await worker.run(settings, DRAFTING, drain=True)
    again = (await pipeline.drafted(conn, post_id)).pictures
    assert again is not None
    assert [o.image_id for p in again.pictures for o in p.options] == [
        o.image_id for p in made.pictures for o in p.options
    ]
    cur = await conn.execute("SELECT count(*) FROM images WHERE post_id = %s", (post_id,))
    assert await cur.fetchone() == (9,)

    # A draft made before images were built has none, and says so.
    await conn.execute(
        "UPDATE stage_runs SET output = output - 'pictures' WHERE post_id = %s AND stage = 'draft'",
        (post_id,),
    )
    assert (await pipeline.drafted(conn, post_id)).pictures is None
    assert await cli._images(conn, post_id, None) == 1
    assert "no pictures: drafted before images were built" in capsys.readouterr().out

    # Once approved, the picks stand.
    await conn.execute(
        "UPDATE posts SET stage = 'publish', state = 'queued' WHERE post_id = %s", (post_id,)
    )
    with pytest.raises(ValueError, match="before the final approval"):
        await images.pick(conn, post_id, made, "cover", 2)


async def _again(conn: psycopg.AsyncConnection, post_id: int) -> None:
    await conn.execute(
        "UPDATE posts SET stage = 'draft', state = 'queued' WHERE post_id = %s", (post_id,)
    )
    await conn.execute(
        "UPDATE stage_runs SET finished_at = NULL, output = NULL WHERE post_id = %s"
        " AND stage = 'draft'",
        (post_id,),
    )


def _provider(calls: list[dict], answer) -> AsyncOpenAI:
    """An OpenAI-compatible images API: ANSWER(body, call number) -> a status and a body."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        status, data = answer(body, len(calls))
        return httpx.Response(status, json=data, headers={"x-request-id": f"img-{len(calls)}"})

    return AsyncOpenAI(
        base_url="https://images.test/v1",
        api_key="k",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _images(n: int) -> dict:
    data = base64.b64encode(_png((1536, 1024))).decode()
    return {"created": 0, "data": [{"b64_json": data} for _ in range(n)]}


def _paid(settings: Settings, **changes: object) -> Settings:
    return settings.model_copy(
        update={
            "image_provider": "openai",
            "image_api_key": "k",
            "image_model": "gpt-image-1-mini",
            "image_price_usd": 0.015,
            "image_budget_usd": 0.1,
        }
        | changes
    )


async def test_a_provider_is_paid_within_the_budget_and_a_refusal_costs_one_picture(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []

    def answer(body: dict, _: int) -> tuple[int, dict]:
        if "lemon" in body["prompt"]:
            error = {"message": "rejected by the safety system", "code": "moderation_blocked"}
            return 400, {"error": error}
        return 200, _images(body["n"])

    monkeypatch.setattr(images, "make_client", lambda _: _provider(calls, answer))
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway([], reply=model)
    )
    post_id = await _at_draft(conn)
    await worker.run(_paid(settings), DRAFTING, drain=True)
    made = (await pipeline.drafted(conn, post_id)).pictures
    assert made is not None and not made.placeholder and made.model == "gpt-image-1-mini"
    # $0.10 at $0.015 an image: 6 images, 2 for each of the 3 pictures.
    assert [(b["n"], b["size"], b["quality"]) for b in calls] == [(2, "1536x1024", "medium")] * 3
    assert [len(p.options) for p in made.pictures] == [2, 2, 0]
    assert made.cost_usd == 0.06 and made.budget_usd == 0.1
    assert made.notes[0].startswith("2 options a picture, not 3: the budget has $0.10 left")
    lemon = made.pictures[2]
    assert lemon.error == "the image provider refused it: rejected by the safety system"
    assert f"section-3: no image ({lemon.error})" in made.notes
    cur = await conn.execute(
        "SELECT DISTINCT provider, model, cost_usd::float, request_id FROM images"
        " WHERE post_id = %s AND picture = 'cover'",
        (post_id,),
    )
    assert await cur.fetchall() == [("openai", "gpt-image-1-mini", 0.015, "img-1")]


async def test_the_posts_cost_cap_cuts_the_options_below_the_image_budget(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        images, "make_client", lambda _: _provider(calls, lambda b, _: (200, _images(b["n"])))
    )
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway([], reply=model)
    )
    post_id = await _at_draft(conn)
    # The image budget would pay for 6 images; the post's whole cap leaves room for 3.
    await worker.run(_paid(settings, post_budget_usd=0.05), DRAFTING, drain=True)
    made = (await pipeline.drafted(conn, post_id)).pictures
    assert made is not None and [len(p.options) for p in made.pictures] == [1, 1, 1]
    assert made.notes[0].startswith("1 options a picture, not 3: the budget has $0.05 left")
    assert made.cost_usd == 0.045


async def test_an_outage_fails_the_stage_after_the_writer_and_the_next_run_makes_only_images(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []

    def answer(body: dict, n: int) -> tuple[int, dict]:
        if n == 1:
            return 503, {"error": {"message": "overloaded"}}
        return 200, _images(body["n"])

    monkeypatch.setattr(images, "make_client", lambda _: _provider(calls, answer))
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway([], reply=model)
    )
    post_id = await _at_draft(conn)
    await worker.run(_paid(settings, image_calls_at_once=1), DRAFTING, drain=True)
    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("score", "queued")
    made = (await pipeline.drafted(conn, post_id)).pictures
    assert made is not None and [len(p.options) for p in made.pictures] == [2, 2, 2]
    # The outage stopped the other pictures' calls; the stage failed once the post was written
    # and checked, and its second run asked the model nothing again: only the images.
    assert len(calls) == 1 + 3
    cur = await conn.execute(
        "SELECT prompt, count(*), count(DISTINCT step) FROM model_calls WHERE post_id = %s"
        " AND error IS NULL GROUP BY prompt ORDER BY prompt",
        (post_id,),
    )
    assert all(n == steps for _, n, steps in await cur.fetchall())


async def test_a_key_the_provider_refuses_fails_the_post(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(body: dict, _: int) -> tuple[int, dict]:
        return 401, {"error": {"message": "Incorrect API key provided"}}

    monkeypatch.setattr(images, "make_client", lambda _: _provider([], answer))
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway([], reply=model)
    )
    post_id = await _at_draft(conn)
    await worker.run(_paid(settings), DRAFTING, drain=True)
    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("draft", "failed")
    assert post.error and "refused the key or the model" in post.error
    # The writer's work is saved: fixing the key and retrying costs only the images.
    cur = await conn.execute(
        "SELECT count(*) FROM steps WHERE post_id = %s AND key LIKE 'write:%%'", (post_id,)
    )
    row = await cur.fetchone()
    assert row is not None and row[0] >= 11


def test_a_paid_provider_needs_a_key_and_a_price() -> None:
    with pytest.raises(ValidationError, match="needs IMAGE_API_KEY, IMAGE_PRICE_USD"):
        Settings(gateway_api_key="x", image_provider="openai")  # pyright: ignore[reportArgumentType]
    Settings(gateway_api_key="x", image_provider="openai", image_api_key="k", image_price_usd=0.01)  # pyright: ignore[reportArgumentType]
