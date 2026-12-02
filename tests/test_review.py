"""The review (Topic 13): a post sent back to an earlier stage (rewind) keeps its last output and
its steps; the outline planned again in the same conversation for a person's note; an edit of
the draft read by code at once, saved as a revision, checked again by both checkers for the parts
that changed only, scored again, and approved with its edit effort; the effort measured word by
word; the review page against a real Postgres: the posts, a new post, the outline to approve or
send back, the draft sentence by sentence beside its sources, pictures, an edit, the approval,
model and web text escaped, and requests from other sites or for other hosts refused."""

import argparse
import json
import re

import fakes
import httpx2 as httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_outline import REPLY, _waiting
from test_scorecard import _drafted
from test_scorecard import model as drafting_model

from blogwriter import (
    app,
    cli,
    factcheck,
    gateway,
    jobs,
    outline,
    pipeline,
    review,
    worker,
    writer,
)
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio

BASE = f"http://127.0.0.1:{app.PORT}"
NOTE = "Put the recipes first."
# The planner's reply to the note: the recipes first.
AGAIN = REPLY | {
    "title": "Sattu for summer: 5 recipes and a cool drink",
    "sections": [REPLY["sections"][3], *REPLY["sections"][:3]],
}


def planner(body: dict) -> str:
    """The planner: REPLY at first; AGAIN once a person's note follows its last reply."""
    messages = body["messages"]
    assert messages[0]["content"].startswith("You plan a blog post")
    return json.dumps(AGAIN if len(messages) > 2 else REPLY)


# Sent back


async def test_a_post_sent_back_keeps_its_last_output_until_the_stage_finishes_again(
    conn: psycopg.AsyncConnection,
) -> None:
    post_id = await _waiting(conn)
    with pytest.raises(ValueError, match="isn't a stage before"):
        await jobs.rewind(conn, post_id, "draft", gate="approve_outline")
    with pytest.raises(ValueError, match="waits at approve_outline, not approve_final"):
        await jobs.rewind(conn, post_id, "draft", gate="approve_final")

    await jobs.rewind(conn, post_id, "outline", gate="approve_outline")

    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state, post.attempts) == ("outline", "queued", 0)
    assert await outline.output(conn, post_id, "outline") is None  # unfinished
    made = await outline.output(conn, post_id, "outline", last=True)
    assert made["title"] == REPLY["title"]  # kept: the stage's base, and the page's meanwhile
    assert (await outline.current(conn, post_id))[1] == "being planned again for your note"
    claimed = await jobs.claim(conn, ["outline"], lease_s=60, max_attempts=3)
    assert claimed is not None
    ctx = jobs.StageContext(conn, claimed, fakes.fake_gateway([], reply=planner), _settings())
    assert (await ctx.last("outline"))["title"] == REPLY["title"]
    with pytest.raises(ValueError, match="isn't waiting"):
        await jobs.rewind(conn, post_id, "outline", gate="approve_outline")


async def test_the_outline_is_planned_again_for_a_note_in_the_same_conversation(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[dict] = []
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=planner)
    )
    post_id = await _waiting(conn)
    for bad, error in [("  ", "the note is empty"), ("x" * 1001, "at most 1000")]:
        with pytest.raises(ValueError, match=error):
            await outline.replan(conn, post_id, bad)

    assert await outline.replan(conn, post_id, NOTE) == 1
    await worker.run(settings, pipeline.RUNNERS, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("approve_outline", "waiting")
    made, state = await outline.current(conn, post_id)
    assert state == "waiting for approval" and made.title == AGAIN["title"]
    assert [s.heading for s in made.sections][0] == "Beyond the glass"
    assert made.notes[0] == f"planned again for your note: {NOTE}"
    (asked,) = requests
    sent = asked["messages"]
    # The first call's system and user messages, its reply, then the note.
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert json.loads(sent[2]["content"]) == REPLY and NOTE in sent[3]["content"]
    cur = await conn.execute(
        "SELECT step FROM model_calls WHERE post_id = %s AND prompt = 'outline' ORDER BY call_id",
        (post_id,),
    )
    assert [s for (s,) in await cur.fetchall()] == ["outline", "outline:note:1"]

    # A second note follows the reply to the first; the CLI sends it.
    args = argparse.Namespace(post_id=post_id, note="Shorter headings.")
    assert await cli._replan(settings, args) == 0
    await worker.run(settings, pipeline.RUNNERS, drain=True)
    second = requests[1]["messages"]
    assert json.loads(second[2]["content"]) == AGAIN and "Shorter headings." in second[3]["content"]
    assert await outline.notes_for(conn, post_id) == [NOTE, "Shorter headings."]


async def test_a_reply_to_a_note_that_isnt_usable_leaves_the_outline_as_it_was(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cut_off(body: dict) -> str:  # the reply to the note ran out of tokens mid-JSON
        return json.dumps(REPLY) if len(body["messages"]) == 2 else '{"title": "Sattu for'

    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway([], reply=cut_off)
    )
    post_id = await _waiting(conn)
    await outline.replan(conn, post_id, NOTE)
    await worker.run(settings, pipeline.RUNNERS, drain=True)
    made, state = await outline.current(conn, post_id)
    assert state == "waiting for approval" and made.made_by == "model"  # not code's fallback
    assert made.title == REPLY["title"] and len(made.sections) == 4
    assert made.notes[0].startswith("the planner's reply to your note wasn't usable")


# Edits


async def _final(conn: psycopg.AsyncConnection, settings: Settings, requests: list) -> int:
    """A post drafted, scored and waiting for its final approval; REQUESTS emptied."""
    post_id = await _drafted(conn, settings, requests)
    await worker.run(settings, {"score": pipeline.score}, drain=True)
    del requests[:]
    return post_id


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    asked: list[dict] = []
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(asked, reply=drafting_model)
    )
    return asked


async def test_an_edit_is_read_by_code_at_once_and_refused_when_it_cant_be_published(
    conn: psycopg.AsyncConnection, settings: Settings, requests: list[dict]
) -> None:
    post_id = await _final(conn, settings, requests)
    d = (await pipeline.drafted(conn, post_id)).draft
    research = fakes.brief()
    made = await outline.approved(conn, post_id)
    profile = fakes.profile()

    text = "Sattu cools you down [F1, f3]. See [the guide](https://acme.test/guide). [gap: a date]"
    edited, changed = review.apply(d, {"text:intro": text}, made, research, profile)
    intro = edited.parts[0]
    assert changed == ["intro"] and intro.edited and intro.cited == ["f1", "f3"]
    assert intro.text.startswith("Sattu cools you down [f1][f3].") and intro.gaps == ["a date"]
    assert "[the guide](https://acme.test/guide)" in edited.markdown  # the person's link stays
    assert "**[GAP: a date]**" in edited.markdown and edited.markdown != d.markdown
    assert edited.words != d.words and [i.kind for i in edited.issues].count("gap") == 1

    bad = [
        ({"text:intro": "It is good [f99]."}, "the opening: the brief has no fact f99"),
        ({"text:closing": "  "}, "the closing: the text is empty"),
        ({"heading:section-1": ""}, "section 1 (What sattu is): the heading is empty"),
        ({"meta_description": "m" * 155}, "the meta description is 155 characters"),
        ({"title": d.title}, "nothing changed"),
    ]
    for form, error in bad:
        with pytest.raises(review.Invalid, match=re.escape(error)):
            review.apply(d, form, made, research, profile)
    slugged, changed = review.apply(d, {"slug": "Sattu: Summer Drinks!"}, made, research, profile)
    assert slugged.slug == "sattu-summer-drinks" and changed == ["slug"]


async def test_an_edit_is_checked_again_for_what_changed_and_approved_with_its_effort(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    requests: list[dict],
    capsys: pytest.CaptureFixture[str],
) -> None:
    post_id = await _final(conn, settings, requests)
    before = await pipeline.drafted(conn, post_id)
    intro = before.draft.parts[0].text
    first, rest = intro.split(". ", 1)
    text = f"{first}. It cures colds in a week. {rest}"  # the fake claim-checker flags "cure"

    saved = await review.revise(conn, post_id, {"text:intro": text, "title": "Sattu for summer"})

    assert (saved.n, saved.changed) == (1, ["title", "intro"])
    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("draft", "queued")
    with pytest.raises(ValueError, match="isn't waiting"):  # one edit at a time
        await review.revise(conn, post_id, {"title": "Another"})
    # While it runs, the last checked draft stays to show.
    assert (await pipeline.drafted(conn, post_id, last=True)).revision == 0

    await worker.run(settings, pipeline.RUNNERS, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("approve_final", "waiting")
    after = await pipeline.drafted(conn, post_id)
    assert after.revision == 1 and after.draft.title == "Sattu for summer"
    assert after.draft.parts[0].edited and after.rounds == before.rounds
    # Both checkers read the opening, the one part that changed; the judge read the post again.
    asked = [(r["gateway"]["feature"], r["messages"][0]["content"][:20]) for r in requests]
    assert sorted(f for f, _ in asked) == ["checker", "checker", "judge"]
    risky = after.claim_check.risky
    assert [(f.part, f.rules) for f in risky] == [("intro", ["disease"])]
    card = await pipeline.scored(conn, post_id)
    assert not card.claim_safety.passed and any("disease" in f.what for f in card.must)

    with pytest.raises(review.MustFix):
        await review.approve_final(conn, post_id, anyway=False)
    record = await review.approve_final(conn, post_id, anyway=True)
    effort = review.Effort.model_validate(record["effort"])
    assert record["revision"] == 1 and record["by"] == "person"
    # The title lost "a cool drink and 5 recipes" (6 words); the opening gained 6.
    assert (effort.changed, effort.words) == (12, len(review.words(before.draft)))
    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("publish", "queued")

    assert await cli._eval(settings, argparse.Namespace(action="edits")) == 0
    out = capsys.readouterr().out
    assert f"post {post_id:>4} {effort.share:>6.1%}" in out and "1 posts: on average" in out
    await cli._show(conn, settings, post_id)
    assert "edits:   1 by the person (title, intro last)" in capsys.readouterr().out


def test_a_recheck_keeps_the_checks_of_the_parts_left_alone() -> None:
    def check(part: str, n: int, verdict: str) -> factcheck.Check:
        return factcheck.Check(part=part, n=n, sentence=f"{part} {n}", verdict=verdict)  # type: ignore[arg-type]

    base = factcheck.report(
        [check("intro", 1, "supported"), check("section-1", 1, "partly"),
         check("closing", 1, "supported")],
        {"intro": ["f1"], "section-1": ["f3"], "closing": []}, ["m1"], ["w"],
        ["section-1: the checker's reply hit its token limit", "intro: old note",
         "code cited the lines the checker found for 1 sentences"],
    )  # fmt: skip
    new = factcheck.report(
        [check("intro", 1, "unsupported"), check("intro", 2, "supported")], {"intro": ["f2"]},
        ["m2"], ["w"], ["intro: new note"],
    )  # fmt: skip
    merged = factcheck.merge(base, new, ["intro", "section-1", "closing"], ["intro"])
    assert [(c.part, c.n, c.verdict) for c in merged.checks] == [
        ("intro", 1, "unsupported"), ("intro", 2, "supported"),
        ("section-1", 1, "partly"), ("closing", 1, "supported"),
    ]  # fmt: skip
    assert merged.lines == {"intro": ["f2"], "section-1": ["f3"], "closing": []}
    assert merged.models == ["m1", "m2"]
    assert "intro: new note" in merged.notes and "intro: old note" not in merged.notes
    assert "section-1: the checker's reply hit its token limit" in merged.notes
    assert any(n.startswith("code cited") for n in merged.notes)


def test_effort_counts_the_words_changed_word_by_word() -> None:
    d = writer.Draft(
        title="Sattu for summer", meta_description="Cool and quick.", slug="s", language="en",
        main_keyword="sattu for summer", outline_by="model", target=100, words=0, parts=[],
        markdown="", sources=[], issues=[], notes=[],
    )  # fmt: skip

    def text(t: str) -> writer.Draft:
        part = writer.Written(key="intro", kind="intro", target=10, text=t, words=0)
        return d.model_copy(update={"parts": [part]})

    base = text("We stir the sattu [f1] into cold water. It keeps for months.")
    assert review.effort(base, base) == review.Effort(words=17, changed=0, share=0.0)
    swapped = review.effort(base, text("We stir the gram flour into cold water. It keeps."))
    assert swapped.changed == 4  # sattu -> gram flour (2), "for months" cut (2)
    assert review.effort(base, text("we stir the sattu into cold water. It keeps for months."))\
        .changed == 1  # case counts  # fmt: skip
    assert review.effort(base, text("")).share == round(11 / 17, 3)  # the title and meta stay


# The page


@pytest.fixture
def client(settings: Settings) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app.create_app(settings))
    return httpx.AsyncClient(transport=transport, base_url=BASE)


async def test_the_page_refuses_other_hosts_and_other_sites(
    conn: psycopg.AsyncConnection, client: httpx.AsyncClient
) -> None:
    r = await client.get("/", headers={"host": "evil.test"})  # DNS rebinding
    assert r.status_code == 421
    r = await client.post("/posts", data={"brand": "acme", "topic": "x"},
                          headers={"origin": "https://evil.test"})  # fmt: skip
    assert r.status_code == 403
    r = await client.post("/posts", data={"brand": "acme", "topic": "x"},
                          headers={"sec-fetch-site": "cross-site"})  # fmt: skip
    assert r.status_code == 403
    r = await client.get("/")
    assert r.status_code == 200
    assert "script-src" not in r.headers["content-security-policy"]  # none: default-src 'none'
    assert r.headers["content-security-policy"].startswith("default-src 'none'")
    assert app.safe_url("javascript:alert(1)") == "#" and app.safe_url(None) == "#"


async def test_a_post_is_queued_from_the_page(
    conn: psycopg.AsyncConnection, client: httpx.AsyncClient
) -> None:
    r = await client.get("/")
    assert "New post" in r.text and 'value="acme"' in r.text
    form = {"brand": "acme", "topic": "Sattu  laddoos", "language": "hinglish", "words": "900"}
    r = await client.post("/posts", data=form, headers={"origin": BASE})
    assert r.status_code == 303
    post_id = int(r.headers["location"].split("/")[2].split("?")[0])
    post = await jobs.get(conn, post_id)
    assert post is not None and (post.topic, post.language, post.target_words) == (
        "Sattu laddoos", "hinglish", 900
    )  # fmt: skip
    page = await client.get(r.headers["location"])
    assert "Queued: the worker researches it next." in page.text
    assert '<meta http-equiv="refresh" content="5">' in page.text  # a worker will be on it
    r = await client.post("/posts", data=form | {"words": "50"})
    assert r.status_code == 400 and "300 to 4,000 words" in r.text and "Sattu  laddoos" in r.text


async def test_the_outline_is_approved_edited_or_sent_back_from_the_page(
    conn: psycopg.AsyncConnection, client: httpx.AsyncClient
) -> None:
    post_id = await _waiting(conn)
    # A quote from a web page with markup in it: shown as text.
    await conn.execute(
        "UPDATE stage_runs SET output = jsonb_set(output, '{facts,0,quote}', %s)"
        " WHERE post_id = %s AND stage = 'research'",
        (Jsonb("<script>alert('quote')</script>"), post_id),
    )
    r = await client.get(f"/posts/{post_id}")
    assert r.status_code == 200 and "Outline ready for review" in r.text
    assert "<script" not in r.text and "&lt;script&gt;alert(&#39;quote&#39;)" in r.text
    assert REPLY["title"] in r.text and "Approve the outline" in r.text
    assert "Plan it again" in r.text and "facts:" in r.text  # the YAML to edit

    made, _ = await outline.current(conn, post_id)
    research = fakes.brief()
    edited = outline.to_yaml(made, post_id, research).replace("- f8", "- f99")
    r = await client.post(f"/posts/{post_id}/outline", data={"yaml": edited})
    assert r.status_code == 400 and "f99" in r.text and "- f99" in r.text  # the edit stays

    r = await client.post(f"/posts/{post_id}/replan", data={"note": NOTE})
    assert r.status_code == 303 and r.headers["location"].endswith("?done=replan")
    r = await client.get(r.headers["location"])
    assert "Sent back to the planner" in r.text and "being planned again" in r.text
    assert NOTE in r.text and 'http-equiv="refresh"' in r.text


async def test_the_draft_is_reviewed_edited_and_approved_from_the_page(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    requests: list[dict],
    client: httpx.AsyncClient,
) -> None:
    post_id = await _final(conn, settings, requests)
    checked = await pipeline.drafted(conn, post_id)
    r = await client.get(f"/posts/{post_id}")
    assert r.status_code == 200 and "Ready for review" in r.text
    # Sentence by sentence: each supported one beside its fact's source, opened at the quote.
    assert '<span class="s ok">Sattu gives 20.6 g of protein per 100 g' in r.text
    assert 'href="https://site1.test/sattu"' in r.text and "tier 1" in r.text
    assert "1 to fix before publishing" in r.text and "placeholders" in r.text
    # What it cost against its cap and the machine time it took, and each stage's share.
    assert "of its $0.70 cap (₹60)" in r.text and "of machine time" in r.text
    assert "<h2>Cost and time</h2>" in r.text and "Writing and checking, attempt 1 by" in r.text
    # The pictures: each option's image, from this post only.
    pics = checked.pictures
    assert pics is not None
    option = pics.pictures[0].options[0]
    assert f"/posts/{post_id}/images/{option.image_id}" in r.text
    image = await client.get(f"/posts/{post_id}/images/{option.image_id}")
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    assert (await client.get(f"/posts/{post_id + 1}/images/{option.image_id}")).status_code == 404
    second = pics.pictures[0].options[1]
    r = await client.post(f"/posts/{post_id}/pick", data={"picture": "cover", "option": "2"})
    assert r.status_code == 303
    cur = await conn.execute("SELECT image_id FROM image_picks WHERE post_id = %s", (post_id,))
    assert await cur.fetchall() == [(second.image_id,)]

    # The approval waits for the fixes, or the box ticked.
    r = await client.post(f"/posts/{post_id}/approve")
    assert r.status_code == 400 and "fixes to make before publishing" in r.text

    # An edit that can't be published keeps what the person typed.
    form = {"text:closing": "Drink it cold [f42]."}
    r = await client.post(f"/posts/{post_id}/edit", data=form)
    assert r.status_code == 400 and "the brief has no fact f42" in r.text
    assert "Drink it cold [f42]." in r.text

    form = {"text:closing": "Make a glass today, and drink it cold."}
    r = await client.post(f"/posts/{post_id}/edit", data=form)
    assert r.status_code == 303
    r = await client.get(r.headers["location"])
    assert "Your edit is saved" in r.text and "Checking your edit 1" in r.text
    await worker.run(settings, pipeline.RUNNERS, drain=True)
    r = await client.get(f"/posts/{post_id}")
    assert "The draft: your edit 1" in r.text and "edited by you" in r.text
    assert "You changed <b>" in r.text and "of the writer's words" in r.text

    r = await client.post(f"/posts/{post_id}/approve", data={"anyway": "yes"})
    assert r.status_code == 303
    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("publish", "queued")
    approval = await outline.output(conn, post_id, "approve_final")
    assert approval["revision"] == 1 and approval["anyway"][0]["where"] == "pictures"
    r = await client.post(f"/posts/{post_id}/approve", data={"anyway": "yes"})  # twice
    assert r.status_code == 400 and "isn&#39;t waiting for its final approval" in r.text


async def test_a_missing_post_and_a_failed_one(
    conn: psycopg.AsyncConnection, client: httpx.AsyncClient
) -> None:
    assert (await client.get("/posts/999")).status_code == 404
    post_id = await jobs.create(conn, brand="acme", topic="Sattu", language="en",
                                target_words=1500)  # fmt: skip
    await conn.execute(
        "UPDATE posts SET state = 'failed', error = 'gave up <b>here</b>' WHERE post_id = %s",
        (post_id,),
    )
    r = await client.get(f"/posts/{post_id}")
    assert "gave up &lt;b&gt;here&lt;/b&gt;" in r.text and "Try again" in r.text
    r = await client.post(f"/posts/{post_id}/retry")
    assert r.status_code == 303
    post = await jobs.get(conn, post_id)
    assert post is not None and post.state == "queued"


def _settings() -> Settings:
    return Settings(gateway_api_key="unused")  # pyright: ignore[reportCallIssue, reportArgumentType]
