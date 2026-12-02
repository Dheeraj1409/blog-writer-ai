"""The outline stage: the FAQ code picks, an outline built from a scripted model's reply (and
fixed where code can check it), a reply with nothing usable falling back to the brief, the
review's errors and notes, the word budget, the stage through the worker against a real
Postgres (asked once, the brief's facts sent as data), and approval: as it is, or as a person
edited it, with an edit that cites a fact the brief doesn't have refused."""

import json

import fakes
import psycopg
import pytest
from psycopg.types.json import Jsonb

from blogwriter import cli, gateway, jobs, outline, pipeline, worker
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio

REPLY = {
    "title": "Sattu for summer: a cool drink and 5 recipes",
    "alternatives": ["Why sattu for summer works", "Sattu sharbat and more"],
    "meta_description": "Sattu for summer: what it is, its protein, and five quick recipes for"
    " hot days, from sharbat to litti.",
    "intro": {"about": "Open in a hot kitchen at noon.", "facts": ["f1"]},
    "sections": [
        {"heading": "What sattu is", "level": 2, "about": "Where it comes from.", "facts": ["f1"]},
        {
            "heading": "Sattu for summer: the numbers",
            "level": 2,
            "about": "Protein and why it keeps.",
            "facts": ["f3", "f6"],
        },
        {"heading": "Sattu sharbat", "level": 3, "about": "The recipe.", "facts": []},
        {"heading": "Beyond the glass", "level": 2, "about": "Litti, parathas.", "facts": ["f8"]},
    ],
    "pictures": [
        {"after": 1, "shows": "a steel bowl of sattu flour"},
        {"after": 3, "shows": "a glass of sattu sharbat with lemon"},
    ],
    "cover": "sattu sharbat on a clay table, morning light",
    "closing": "Invite readers to make a glass today.",
}


def _build(reply: dict | None, **brief_changes: object) -> outline.Outline:
    research = fakes.brief(**brief_changes)
    return outline.build(reply, research, fakes.profile())


# The FAQ


def test_the_faq_is_answered_questions_the_search_box_first_none_about_a_disease() -> None:
    faq, unmatched = outline.pick_faq(fakes.brief())
    assert unmatched == []
    # q2 (diabetics) asks about a disease; q4 has no answer.
    assert [f.question for f in faq] == ["q1", "q5", "q3", "q6", "q7"]
    # Of q5's four facts only f5 says "drink". The check is a word match: it dropped the
    # sharbat recipe (f4), a right answer in other words, as well as two wrong ones.
    assert faq[1].facts == ["f5"]


def test_a_fact_counts_as_an_answer_only_if_it_shares_a_word_with_the_question() -> None:
    research = fakes.brief()
    wrong = research.questions[2].model_copy(update={"facts": ["f7", "f8"]})  # protein? a jar
    questions = [*research.questions[:2], wrong, *research.questions[3:]]
    research = research.model_copy(update={"questions": questions})
    faq, unmatched = outline.pick_faq(research)
    assert unmatched == ["q3"] and "q3" not in [f.question for f in faq]
    made = outline.build(REPLY, research, fakes.profile())
    assert made.repairs[0] == (
        "left out of the FAQ: q3; no fact the brief tags to them shares a word with the question"
    )
    # Where words can't tell, the tags stand, with a note: a question that is only the subject,
    # and one whose words are in no fact (an answer in other words; a Hinglish question).
    jar = research.facts[6:7]
    only_subject = research.questions[0].model_copy(update={"text": "What is sattu?"})
    assert outline.answers(only_subject, jar, research) == ["f7"]
    hinglish = research.questions[0].model_copy(update={"text": "Sattu kab khana chahiye?"})
    assert outline.answers(hinglish, jar, research) == ["f7"]
    assert "FAQ answers words can't check: q1, q6 (no fact uses their words)" in "\n".join(
        made.notes
    )  # "What is sattu made of?", "What dishes use sattu?": right answers, other words


def test_an_outline_is_built_from_the_reply() -> None:
    made = _build(REPLY)
    assert made.made_by == "model" and made.repairs == []
    assert made.title == REPLY["title"] and len(made.alternatives) == 2
    assert made.slug == "sattu-for-summer"
    assert [(s.level, s.heading, s.facts) for s in made.sections] == [
        (2, "What sattu is", ["f1"]),
        (2, "Sattu for summer: the numbers", ["f3", "f6"]),
        (3, "Sattu sharbat", []),
        (2, "Beyond the glass", ["f8"]),
    ]
    assert [s.picture for s in made.sections] == [
        "a steel bowl of sattu flour",
        None,
        "a glass of sattu sharbat with lemon",
        None,
    ]
    assert made.cta.text == "Try Acme Sattu"  # the brand's, not the model's
    # Every part's share adds up to the target: the opening and closing fixed, 60 words an FAQ
    # answer, the sections the rest by the facts they cite.
    words = [made.intro.words, *(s.words for s in made.sections), *(f.words for f in made.faq)]
    assert sum(words) + made.closing.words == 1500
    assert (made.intro.words, made.closing.words, made.faq[0].words) == (120, 110, 60)
    assert made.sections[1].words > made.sections[0].words > made.sections[2].words
    # Nothing to fix, two things to look at.
    assert made.notes == [
        "FAQ answers words can't check: q1, q6 (no fact uses their words); read their facts'"
        " quotes",
        "left out of the FAQ, as about a disease: q2 (add one back only if the brand reports"
        " what studies found)",
        "3 of 8 facts unused, tier 1 among them: f2, f7",
    ]
    errors, _ = outline.review(made, fakes.brief(), fakes.profile())
    assert errors == []


def test_code_fixes_what_it_can_check_and_says_so() -> None:
    reply = json.loads(json.dumps(REPLY))
    reply["title"] = "A cool drink for hot days"  # no keyword; the second alternative has it
    reply["alternatives"] = ["Why sattu works", "Sattu for summer, made simple"]
    reply["meta_description"] = (
        "Sattu for summer is roasted gram flour, stirred into cold water. "
        "Here is what the sources say about its protein, how to store it, and five recipes "
        "for drinks, parathas and laddoos that take minutes."
    )
    reply["sections"][0]["heading"] = "## 1. What sattu is"
    reply["sections"][0]["level"] = 3  # an H3 with no H2 before it
    reply["sections"][1]["facts"] = ["f3 [s1, tier 1]: sattu gives 20.6 g", "F6", "12", "f99", "f3"]
    reply["sections"].append({"heading": "Conclusion", "level": 2, "about": "", "facts": ["f7"]})
    reply["pictures"] = [
        {"after": 9, "shows": "a picture of nothing"},
        {"after": 2, "shows": "a jar of sattu"},
        {"after": 2, "shows": "a second picture after the same section"},
    ]
    made = _build(reply)

    assert made.title == "Sattu for summer, made simple"
    assert made.alternatives == ["A cool drink for hot days", "Why sattu works"]
    assert made.meta_description == (
        "Sattu for summer is roasted gram flour, stirred into cold water."
    )  # cut at a sentence, under 155
    assert (made.sections[0].level, made.sections[0].heading) == (2, "What sattu is")
    assert made.sections[1].facts == ["f3", "f6"]
    # One picture kept, one more placed on the first main section citing the most facts.
    assert [s.picture is not None for s in made.sections] == [True, True, False, False]
    assert made.repairs == [
        "dropped the headings for parts code adds (the intro, the FAQ, the closing): Conclusion",
        "dropped 2 picture ideas: after a section that isn't there or has one, or past 4",
        "added 1 picture ideas from headings: describe what they show",
        "the title lacked the main keyword: an alternative that has it is first",
        "cut the meta description to 64 characters: check it reads well",
        "read 1 fact lines the model copied whole as their ids",
        "dropped 2 fact ids the brief doesn't have: 12, f99",
    ]
    assert outline.review(made, fakes.brief(), fakes.profile())[0] == []


def test_a_reply_with_nothing_usable_falls_back_to_the_brief() -> None:
    for reply in (None, {"title": "Sattu for summer", "sections": [{"heading": " "}]}):
        made = _build(reply)
        assert made.made_by == "fallback"
        # A section per answered question not in the FAQ (none here), then the facts left.
        assert [s.heading for s in made.sections] == ["What the sources say about sattu"]
        assert made.sections[0].facts == ["f2", "f4", "f7"]
        assert made.sections[0].picture is not None  # one section: one picture is all there is
        assert outline.review(made, fakes.brief(), fakes.profile())[0] == []
    assert made.title == "Sattu for summer"  # the model's title is kept
    assert made.repairs[0].startswith("the model's reply had no usable sections")


# The review


def test_the_review_notes_risky_wording_avoid_words_and_picture_rules() -> None:
    reply = json.loads(json.dumps(REPLY))
    reply["sections"][2]["heading"] = "Sattu cures acidity"
    reply["sections"][0]["about"] = "A detox drink, the ultimate superfood."
    reply["pictures"][0]["shows"] = "a woman smiling over a packet of sattu"
    made = _build(reply)
    notes = "\n".join(made.notes)
    assert "heading 3: disease claim ('cures')" in notes
    assert "section 1: health claim ('detox')" in notes
    assert "section 1: 'superfood' is on the brand's avoid list" in notes
    assert "picture after 1: 'packet': no text, labels, logos or packaging" in notes
    assert "picture after 1: 'smiling': the brand's pictures show no people" in notes


def test_facts_cited_whose_quotes_make_claims_get_a_note() -> None:
    research = fakes.brief()
    toxins = research.facts[0].model_copy(update={"quote": "Sattu flushes out toxins."})
    research = research.model_copy(update={"facts": [toxins, *research.facts[1:]]})
    made = outline.build(REPLY, research, fakes.profile())
    assert outline.risky_facts(made, research, fakes.profile()) == ["f1 (health: 'toxins')"]
    assert any(n.startswith("facts cited whose quotes make claims") for n in made.notes)


def test_an_outline_the_spec_wouldnt_take_has_errors() -> None:
    made = _build(REPLY)
    sections = [s.model_copy(update={"picture": "a bowl"}) for s in made.sections]
    sections[0] = sections[0].model_copy(update={"facts": ["f1", "f42"]})
    faq = [*made.faq, outline.Faq(question="q99", text="Is it vegan?", facts=["f1"])]
    bad = made.model_copy(
        update={"meta_description": "x" * 155, "sections": sections, "faq": faq, "cover": ""}
    )
    errors, notes = outline.review(bad, fakes.brief(), fakes.profile())
    assert errors == [
        "facts the brief doesn't have: f42",
        "the meta description is 155 characters; the spec says under 155",
        "no cover picture",  # 4 pictures is fine
        "FAQ 'Is it vegan?': the brief has no question q99",
    ]
    assert "6 FAQ questions" not in "\n".join(notes)  # 6 is in range


def test_a_disease_question_put_back_in_the_faq_gets_a_note() -> None:
    made = _build(REPLY)
    faq = [*made.faq, outline.Faq(question="q2", text="Is sattu good for diabetics?", facts=["f2"])]
    _, notes = outline.review(made.model_copy(update={"faq": faq}), fakes.brief(), fakes.profile())
    assert any("asks about a disease: answer only with what a source says" in n for n in notes)
    assert not any(n.startswith("left out of the FAQ") for n in notes)


def test_has_phrase_ignores_case_and_punctuation_but_keeps_order() -> None:
    assert outline.has_phrase("Sattu, for Summer!", "sattu for summer")
    assert not outline.has_phrase("Summer sattu for all", "sattu for summer")
    assert not outline.has_phrase("sattuforsummer", "sattu for summer")
    assert outline.slugify("Sattu ke Fayde: garmi mein!") == "sattu-ke-fayde-garmi-mein"
    assert outline.slugify("सत्तू") == "post"


# The stage


def model(body: dict) -> str:
    assert body["messages"][0]["content"].startswith("You plan a blog post")
    return json.dumps(REPLY)


async def _at_outline(conn: psycopg.AsyncConnection, **changes: object) -> int:
    post_id = await jobs.create(
        conn, brand="acme", topic="Sattu for summer: benefits and 5 recipes", language="en",
        target_words=1500,
    )  # fmt: skip
    await conn.execute(
        "INSERT INTO stage_runs (post_id, stage, finished_at, output)"
        " VALUES (%s, 'research', now(), %s)",
        (post_id, Jsonb(fakes.brief(**changes).model_dump(mode="json"))),
    )
    await conn.execute("UPDATE posts SET stage = 'outline' WHERE post_id = %s", (post_id,))
    return post_id


async def test_the_worker_plans_the_outline_and_the_post_waits_for_a_person(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[dict] = []
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=model)
    )
    post_id = await _at_outline(conn)

    await worker.run(settings, pipeline.RUNNERS, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("approve_outline", "waiting")
    assert jobs.status(post) == "Outline ready for review"
    made, state = await outline.current(conn, post_id)
    assert state == "waiting for approval" and made.title == REPLY["title"]
    (request,) = requests
    assert request["gateway"]["feature"] == "planner"
    user = request["messages"][1]["content"]
    # The facts and the angle are a model's words about page text: sent as data.
    assert "PAGE START" in user and "f3 [s1, tier 1]: sattu gives 20.6 g of protein" in user
    assert "- How to make sattu drink?" in user  # in the FAQ: no section on it
    assert "diabetics" not in user  # a disease question never reaches the planner
    cur = await conn.execute(
        "SELECT role, prompt, prompt_version, step FROM model_calls WHERE post_id = %s",
        (post_id,),
    )
    assert await cur.fetchall() == [("planner", "outline", outline.OUTLINE_VERSION, "outline")]
    with pytest.raises(LookupError, match="isn't approved"):
        await outline.approved(conn, post_id)


async def test_a_rerun_asks_the_model_nothing_again(conn: psycopg.AsyncConnection) -> None:
    post_id = await _at_outline(conn)
    post = await jobs.claim(conn, ["outline"], lease_s=60, max_attempts=3)
    assert post is not None and post.post_id == post_id
    requests: list[dict] = []
    ctx = jobs.StageContext(conn, post, fakes.fake_gateway(requests, reply=model), _settings())
    first = await outline.plan(ctx)
    again = await outline.plan(ctx)  # after a crash
    assert again == first and len(requests) == 1


def _settings() -> Settings:
    return Settings(gateway_api_key="unused")  # pyright: ignore[reportCallIssue, reportArgumentType]


async def _waiting(conn: psycopg.AsyncConnection) -> int:
    post_id = await _at_outline(conn)
    post = await jobs.claim(conn, ["outline"], lease_s=60, max_attempts=3)
    assert post is not None
    ctx = jobs.StageContext(conn, post, fakes.fake_gateway([], reply=model), _settings())
    await jobs.finish(conn, post, await outline.run(ctx))
    return post_id


# Approval


async def test_an_outline_approved_as_it_is_goes_to_the_writer(
    conn: psycopg.AsyncConnection,
) -> None:
    post_id = await _waiting(conn)
    made, edited = await outline.approve(conn, post_id)
    assert not edited
    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("draft", "queued")
    assert await outline.approved(conn, post_id) == made
    assert (await outline.current(conn, post_id))[1] == "approved by person"
    with pytest.raises(ValueError, match="isn't waiting for its outline"):
        await outline.approve(conn, post_id)


async def test_a_file_approved_unchanged_is_a_plain_approval(
    conn: psycopg.AsyncConnection,
) -> None:
    post_id = await _waiting(conn)
    made, _ = await outline.current(conn, post_id)
    text = outline.to_yaml(made, post_id, fakes.brief())
    assert text.startswith(f"# The outline of post {post_id}: Sattu for summer")
    assert outline.from_yaml(text) == made.model_copy(update={"repairs": [], "notes": []})
    approved_one, edited = await outline.approve(conn, post_id, outline.from_yaml(text))
    assert not edited and approved_one == made


async def test_an_edited_outline_is_checked_and_becomes_the_writers(
    conn: psycopg.AsyncConnection, capsys: pytest.CaptureFixture[str]
) -> None:
    post_id = await _waiting(conn)
    made, _ = await outline.current(conn, post_id)
    text = outline.to_yaml(made, post_id, fakes.brief())

    # A section pointed at a fact the brief doesn't have: refused, and the post still waits.
    with pytest.raises(ValueError, match="facts the brief doesn't have: f80"):
        await outline.approve(conn, post_id, outline.from_yaml(text.replace("- f8", "- f80")))
    with pytest.raises(ValueError, match="doesn't hold an outline"):
        outline.from_yaml(text.replace("heading:", "headline:", 1))  # a typo in a key
    post = await jobs.get(conn, post_id)
    assert post is not None and post.state == "waiting"

    # A real edit: a heading rewritten, and a question of the person's own in the FAQ.
    mine = outline.from_yaml(text.replace("Beyond the glass", "Sattu for summer meals"))
    own = outline.Faq(question=None, text="Is sattu gluten free?", facts=["f1"], words=60)
    approved_one, edited = await outline.approve(
        conn, post_id, mine.model_copy(update={"faq": [*mine.faq, own]})
    )
    assert edited and approved_one.made_by == "person"
    writer_gets = await outline.approved(conn, post_id)
    assert writer_gets == approved_one
    assert writer_gets.sections[-1].heading == "Sattu for summer meals"
    assert writer_gets.faq[-1] == own
    # The notes are the edit's own, from the same review.
    assert writer_gets.notes == outline.review(writer_gets, fakes.brief(), fakes.profile())[1]
    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("draft", "queued")

    assert await cli._outline(conn, post_id, as_yaml=False) == 0
    out = capsys.readouterr().out
    assert "state:        approved, as edited by a person" in out
    assert '"Sattu gives 20.6 g of protein per 100 g."' in out  # each fact with its quote


async def test_approve_refuses_the_wrong_gate(conn: psycopg.AsyncConnection) -> None:
    post_id = await _waiting(conn)
    with pytest.raises(ValueError, match="waits at approve_outline, not approve_final"):
        await jobs.approve(conn, post_id, gate="approve_final")


async def test_an_eval_posts_outline_is_the_writers_as_planned(
    conn: psycopg.AsyncConnection,
) -> None:
    post_id = await _at_outline(conn)
    cur = await conn.execute(
        "INSERT INTO eval_runs (name, brand_id, testset_sha256, settings)"
        " SELECT 'r1', brand_id, 'x', '{}' FROM brands WHERE slug = 'acme' RETURNING run_id"
    )
    (run_id,) = await cur.fetchone()  # type: ignore[misc]
    await conn.execute(
        "UPDATE posts SET eval_run = %s, eval_item = 't1' WHERE post_id = %s", (run_id, post_id)
    )
    post = await jobs.claim(conn, ["outline"], lease_s=60, max_attempts=3)
    assert post is not None
    ctx = jobs.StageContext(conn, post, fakes.fake_gateway([], reply=model), _settings())
    await jobs.finish(conn, post, await outline.run(ctx))
    made, state = await outline.current(conn, post_id)
    assert state == "approved by eval run"
    assert await outline.approved(conn, post_id) == made
