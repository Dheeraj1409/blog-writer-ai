"""The writer: the parts the outline asks for, each call's prompt (its facts as data, the post as a
map), a reply cleaned (citations kept only if given, links unlinked, headings and preambles
dropped, an unfinished sentence cut, long paragraphs split), the post rendered (headings word for
word, links to the quotes, gaps in bold, pictures, the call to action, sources), the checks
(numbers, figures, claims, avoid words, script, gaps), the length round, and the stage through
the worker against a real Postgres: asked once per part, asked again for length, a rerun that
asks nothing again, the post on to the scorecard."""

import json
import re

import fakes
import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_outline import REPLY

from blogwriter import cli, evals, gateway, images, jobs, outline, pipeline, worker, writer
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio
# A worker that runs the draft stage only (`worker --stages draft`): these tests end where the
# post waits for its scorecard.
DRAFTING = {"draft": pipeline.draft}


def _outline(**brief_changes: object) -> outline.Outline:
    return outline.build(REPLY, fakes.brief(**brief_changes), fakes.profile())


def _part(key: str, made: outline.Outline | None = None) -> writer.Part:
    return next(p for p in writer.parts(made or _outline()) if p.key == key)


# The parts and the prompt


def test_the_parts_follow_the_outline_and_add_up_to_the_target() -> None:
    made = _outline()
    parts = writer.parts(made)
    assert [p.key for p in parts] == [
        "intro", "section-1", "section-2", "section-3", "section-4",
        "faq-1", "faq-2", "faq-3", "faq-4", "faq-5", "closing",
    ]  # fmt: skip
    assert sum(p.target for p in parts) == 1500
    section = parts[2]
    assert (section.heading, section.level, section.planned) == (
        "Sattu for summer: the numbers", 2, ["f3", "f6"]
    )  # fmt: skip
    assert parts[3].level == 3 and parts[3].picture == "a glass of sattu sharbat with lemon"
    assert parts[5].heading == "What is sattu made of?" and parts[5].planned == ["f1"]


def test_a_part_gets_only_its_facts_as_data_and_the_post_as_a_map() -> None:
    made = _outline()
    system, user = writer.messages(_part("section-2", made), made, fakes.brief(), fakes.profile())
    assert system["content"] == writer.WRITE_SYSTEM
    text = user["content"]
    assert ">> ## Sattu for summer: the numbers" in text and "   ### Sattu sharbat" in text
    assert "   FAQ: What is sattu made of?" in text
    assert "closing, then the call to action: Try Acme Sattu" in text
    assert 'heading "Sattu for summer: the numbers": Protein and why it keeps. About' in text
    # Its two facts, with their sites, inside the data marks; no other fact.
    data = text[text.index("PAGE START") :]
    assert "f3 (site1.test): Sattu gives 20.6 g of protein per 100 g." in data
    assert "f6 (site1.test): Roasting lowers its moisture." in data
    assert "f8" not in text and "PAGE END" in data
    # How to cite comes last, after the facts, with the part's own first id.
    assert text.rstrip().split("\n")[-1] == writer.CITE.format(id="f3")
    assert "Do: opens in the kitchen." in text  # a reviewed voice guide's dos
    # No sample of the brand's writing: llama3.2 copied one into the post.
    assert "Stir the sattu into a little water" not in text


def test_a_part_with_no_facts_is_told_to_state_none() -> None:
    made = _outline()
    _, user = writer.messages(_part("section-3", made), made, fakes.brief(), fakes.profile())
    assert "This part has no facts" in user["content"]
    assert "Facts: none for this part." in user["content"]
    assert "PAGE START" not in user["content"]
    _, intro = writer.messages(_part("intro", made), made, fakes.brief(), fakes.profile())
    assert 'Use the words "sattu for summer" in the first two sentences' in intro["content"]
    _, closing = writer.messages(_part("closing", made), made, fakes.brief(), fakes.profile())
    assert 'The call to action "Try Acme Sattu" follows it' in closing["content"]
    assert "This part has no facts" not in closing["content"]  # a closing needs none


def test_a_hinglish_post_and_an_unreviewed_voice() -> None:
    made = _outline()
    profile = fakes.profile()
    profile = profile.model_copy(
        update={"voice": profile.voice.model_copy(update={"reviewed": False})}
    )
    research = fakes.brief(language="hinglish")
    _, user = writer.messages(_part("intro", made), made, research, profile)
    assert "Language: Hinglish" in user["content"] and "Never Devanagari" in user["content"]
    # A model's draft of the voice listed recipe steps as dos (Topic 2): only a person's are sent.
    assert "Do:" not in user["content"]


# A reply, cleaned


MESSY = (
    "Here is the section:\n"
    "## Sattu for summer: the numbers\n"
    "Sattu gives 20.6 g of protein per 100 g. [F3, f9] Roasting lowers its moisture (f6)."
    " See [ICMR](https://nin.res.in/x) or www.example.com for more. It keeps well [f3]. It is"
    " light. And one more [gap: how long it keeps in a jar].\n\n"
    "The last one is cut off mid"
)


def test_a_reply_is_cleaned_and_its_citations_kept_only_if_given() -> None:
    w = writer.build(_part("section-2"), MESSY, "length", fakes.brief())
    assert w.text == (
        "Sattu gives 20.6 g of protein per 100 g [f3]. Roasting lowers its moisture [f6]. See"
        " ICMR or for more.\n\nIt keeps well [f3]. It is light. And one more [gap: how long it"
        " keeps in a jar]."
    )
    assert w.cited == ["f3", "f6"] and w.dropped == ["f9"]
    assert w.gaps == ["how long it keeps in a jar"]
    assert (w.unlinked, w.long_paragraphs) == (2, 1)
    assert w.words == writer.count(w.text) == 28  # the gap mark is not words of the post
    assert [r.split(":")[0] for r in w.repairs] == [
        "dropped the model's preamble",
        "dropped 1 headings the model wrote",
        "unlinked 2 links the model typed",
        "dropped 1 citations of facts it wasn't given",
        "the reply hit its token limit",
        "split 1 paragraphs of more than 3 sentences",
    ]


@pytest.mark.parametrize(
    ("written", "kept"),
    [
        ("Sattu is roasted gram flour [f1].", "Sattu is roasted gram flour [f1]."),
        ("Sattu is roasted gram flour. [f1]", "Sattu is roasted gram flour [f1]."),
        ("Sattu is roasted gram flour[F1].", "Sattu is roasted gram flour [f1]."),
        ("Sattu is roasted gram flour (f1).", "Sattu is roasted gram flour [f1]."),
        ("Sattu is roasted gram flour [f 1, f3].", "Sattu is roasted gram flour [f1][f3]."),
        ("Sattu is roasted gram flour [f1][f3].", "Sattu is roasted gram flour [f1][f3]."),
        ("Sattu is roasted gram flour [facts: f1 and 3].", "Sattu is roasted gram flour [f1][f3]."),
        ("Sattu is roasted gram flour [f2].", "Sattu is roasted gram flour."),  # not given
        ("Mix 1-2 spoons (about 20 g) in water.", "Mix 1-2 spoons (about 20 g) in water."),
    ],
)
def test_the_ways_models_cite(written: str, kept: str) -> None:
    part = writer.Part(key="section-9", kind="section", planned=["f1", "f3"], target=100)
    assert writer.build(part, written, "stop", fakes.brief()).text == kept


def test_the_facts_list_copied_back_from_the_prompt_is_dropped() -> None:
    reply = (
        "If you've never made it, start here. PAGE START ce64b8ed2a943c00 id=facts tier=None"
        " url=(the research brief)\nf1 (site1.test): Sattu is roasted gram flour.\n"
        "PAGE END ce64b8ed2a943c00\nIt keeps for months [f1]."
    )
    w = writer.build(_part("section-1"), reply, "stop", fakes.brief())
    assert w.text == "If you've never made it, start here.\n\nIt keeps for months [f1]."
    assert w.repairs[0] == "dropped the facts list the model copied from its prompt"
    # A label inside a line, its quote pasted after it (the second real run): the label goes.
    reply = "It is an old food. f1 (site1.test): Sattu is roasted gram flour [f1]."
    w = writer.build(_part("section-1"), reply, "stop", fakes.brief())
    assert w.text == "It is an old food. Sattu is roasted gram flour [f1]."
    assert w.repairs == ["dropped 1 fact labels the model copied from its prompt"]


def test_a_heading_repeated_in_bold_is_dropped_and_lists_stay() -> None:
    part = _part("section-3")  # Sattu sharbat
    reply = "**Sattu sharbat**\n\nYou need:\n- 2 spoons of sattu\n- 1 glass of water\n\nStir."
    w = writer.build(part, reply, "stop", fakes.brief())
    assert w.text == "You need:\n- 2 spoons of sattu\n- 1 glass of water\n\nStir."
    assert w.repairs == ["dropped the heading the model repeated as its first line"]


# The post


def _written(made: outline.Outline, texts: dict[str, str]) -> list[writer.Written]:
    research = fakes.brief()
    return [
        writer.build(p, texts.get(p.key, "Stir it into cold water."), "stop", research)
        for p in writer.parts(made)
    ]


def test_the_post_is_rendered_with_links_headings_pictures_and_the_cta() -> None:
    made = _outline()
    texts = {
        "intro": "Sattu for summer is roasted gram flour [f1].",
        "section-2": "It gives 20.6 g of protein per 100 g [f3]. Roasting lowers its moisture"
        " [f6][f3].",
        "section-4": "Cooks stuff it into litti [f8]. Not known: [gap: how much is eaten].",
    }
    d = writer.assemble(made, _written(made, texts), fakes.brief(), fakes.profile())
    md = d.markdown
    assert md.startswith("Sattu for summer is roasted gram flour ([site1.test](")
    # One link per source: f6 and f3 are both from s1. The link opens the fact's page.
    assert "moisture ([site1.test](https://site1.test/sattu))." in md
    assert "litti ([site3.test](https://site3.test/sattu))." in md
    assert "**[GAP: how much is eaten]**" in md
    headings = re.findall(r"^#+ .*$", md, re.M)
    assert headings == [
        "## What sattu is",
        "## Sattu for summer: the numbers",
        "### Sattu sharbat",
        "## Beyond the glass",
        "## Frequently asked questions",
        "### What is sattu made of?",
        "### How to make sattu drink?",
        "### How much protein does sattu have?",
        "### What dishes use sattu?",
        "### Why is sattu roasted?",
        "## Sources",
    ]
    assert "<!-- picture: a steel bowl of sattu flour -->" in md
    body, sources = md.split("## Sources")
    assert body.rstrip().endswith("**[Try Acme Sattu](https://acme.test/sattu)**")
    assert d.sources == ["s1", "s3"]
    assert sources.strip().split("\n") == [
        "- [Page 1 (site1.test)](https://site1.test/sattu)",
        "- [Page 3 (site3.test)](https://site3.test/sattu)",
    ]
    assert d.gaps == [("section-4", "how much is eaten")]


def test_a_url_with_brackets_stays_one_link() -> None:
    assert writer.md_url("https://en.wikipedia.org/wiki/Sattu_(flour)") == (
        "https://en.wikipedia.org/wiki/Sattu_%28flour%29"
    )


# The checks


def test_the_checks_find_numbers_figures_claims_words_script_and_gaps() -> None:
    made = _outline()
    texts = {
        "intro": "Sattu for summer is roasted gram flour [f1].",
        # f3's quote says 20.6 g in 100 g: 25 isn't there.
        "section-2": "It gives 25 g of protein per 100 g [f3]. Roasting lowers its moisture [f6].",
        # A figure with no source, a disease claim, an avoid word, Devanagari, a gap.
        "section-4": "A glass has 12 g of fibre. It cures acidity. A superfood for litti [f8]."
        " Ise सत्तू kehte hain [f8]. [gap: how much is eaten]",
    }
    d = writer.assemble(made, _written(made, texts), fakes.brief(), fakes.profile())
    found = {(i.part, i.kind, i.detail) for i in d.issues}
    assert found == {
        ("section-2", "number", "25 not in the quotes of f3"),
        ("section-4", "figure", "'12 g' with no fact cited"),
        ("section-4", "claim", "disease: 'cures'"),
        ("section-4", "avoid", "'superfood' is on the brand's avoid list"),
        ("section-4", "script", "Devanagari letters in a post written in Latin letters"),
        ("section-4", "gap", "how much is eaten"),
    }
    number = next(i for i in d.issues if i.kind == "number")
    assert number.sentence == "It gives 25 g of protein per 100 g."
    assert writer.keyword_first(d)
    assert "1 gaps marked: facts the writer needed and the brief doesn't have" in d.notes


def test_a_sentence_copied_from_a_brand_sample_is_an_issue() -> None:
    made = _outline()
    texts = {"section-3": "Stir the sattu into a little water first, then top up the glass."}
    d = writer.assemble(made, _written(made, texts), fakes.brief(), fakes.profile())
    (copied,) = [i for i in d.issues if i.kind == "copied"]
    assert (copied.part, copied.detail) == (
        "section-3", "8 words or more in a row from the sample 01.md"
    )  # fmt: skip
    # A source's quote pasted whole is copying too; a short fact restated word for word isn't.
    long_quote = (
        "Families in Bihar drink sattu sharbat on hot afternoons with lemon, salt and a pinch of"
        " jeera."
    )
    research = fakes.brief()
    facts = [
        f.model_copy(update={"quote": long_quote}) if f.id == "f8" else f for f in research.facts
    ]
    research = research.model_copy(update={"facts": facts})
    texts = {
        "section-2": "Sattu gives 20.6 g of protein per 100 g [f3].",
        "section-4": f"As one page puts it, {long_quote[0].lower()}{long_quote[1:]} [f8]",
    }
    d = writer.assemble(made, _written(made, texts), research, fakes.profile())
    (pasted,) = [i for i in d.issues if i.kind == "copied"]
    assert (pasted.part, pasted.detail) == (
        "section-4", "12 words or more in a row from f8's quote (site3.test)"
    )  # fmt: skip


def test_notes_on_length_the_keyword_and_planned_facts() -> None:
    made = _outline()
    d = writer.assemble(made, _written(made, {"intro": "Hello."}), fakes.brief(), fakes.profile())
    assert d.words < 1350
    assert f"{d.words} words; the target is 1500 (1350-1650)" in d.notes
    assert "the first paragraph lacks the main keyword (sattu for summer)" in d.notes
    assert "the opening: planned facts not cited: f1" in d.notes
    assert "section 2 (Sattu for summer: the numbers): planned facts not cited: f3, f6" in d.notes


# Length


def _sized(made: outline.Outline, shares: dict[str, float]) -> list[writer.Written]:
    """Parts at SHARES of their targets (1.0 when not named)."""
    out = []
    for p in writer.parts(made):
        n = round(p.target * shares.get(p.key, 1.0))
        out.append(writer.build(p, " ".join(["word"] * n) + ".", "stop", fakes.brief()))
    return out


def test_a_post_within_ten_percent_asks_nothing_again() -> None:
    made = _outline()
    assert writer.length_round(_sized(made, {"section-2": 0.7}), 1500) == []  # 1392 words


def test_a_short_post_asks_again_every_part_well_short_of_its_share() -> None:
    made = _outline()
    shares = {"section-2": 0.4, "section-4": 0.5, "section-1": 0.85, "intro": 0.3}
    written = _sized(made, shares | {"faq-1": 0.95, "closing": 1.2})
    assert sum(w.words for w in written) < 1350
    # More than 10% short: intro, section-1, section-2, section-4. faq-1 is 5% short; the
    # closing is long, the wrong way.
    assert writer.length_round(written, 1500) == [0, 1, 2, 4]


def test_a_long_post_asks_again_every_part_well_over_its_share() -> None:
    made = _outline()
    written = _sized(made, {"section-2": 1.6, "faq-1": 2.0, "faq-2": 1.05})  # 1779 words
    assert writer.length_round(written, 1500) == [2, 5]


def test_a_rewrite_sends_as_many_notes_as_fit_the_writers_context_window() -> None:
    part = writer.Part(key="section-1", kind="section", target=100)  # max_tokens 300
    base = [
        {"role": "system", "content": "s" * 4000},
        {"role": "user", "content": "u" * 4000},
        {"role": "assistant", "content": "a" * 2000},
    ]  # 2,512 tokens as the gateway counts them
    notes = [f"Sentence {i}: " + "n" * 590 for i in range(10)]  # about 150 tokens each
    kept = writer.fitting(base, notes, part, 4096)
    assert kept == notes[: len(kept)] and 0 < len(kept) < len(notes)
    asked = "\n".join(f"- {n}" for n in kept)
    sent = [*base, {"role": "user", "content": writer.REWRITE.format(notes=asked, target=100)}]
    assert writer.tokens(sent) + writer.max_tokens(part) <= 4096
    assert writer.fitting(base, notes, part, 1000) == notes[:1]  # one at least
    assert writer.fitting(base, notes, part, 128_000) == notes


def test_the_reply_nearer_the_share_is_kept() -> None:
    part = writer.Part(key="section-1", kind="section", target=100)
    short = writer.build(part, " ".join(["word"] * 40) + ".", "stop", fakes.brief())
    good = writer.build(part, " ".join(["word"] * 95) + ".", "stop", fakes.brief())
    worse = writer.build(part, " ".join(["word"] * 30) + ".", "stop", fakes.brief())
    assert writer.closer(short, good).words == 95 and writer.closer(short, good).asked_again
    kept = writer.closer(short, worse)
    assert kept.words == 40 and kept.repairs[-1].endswith("the first reply stands")


# The stage


FILLER = "Stir it into cold water and drink it slowly in the afternoon."  # 12 words


def model(body: dict) -> str:
    """A writer that cites each fact it's given, then fills to half its share the first time
    and to its share when asked again; the draft stage's fact-checker is fakes.checker."""
    messages = body["messages"]
    if body.get("gateway", {}).get("feature") == "checker":
        return fakes.checker(body)
    if messages[0]["content"] == images.WORDS_SYSTEM:
        return fakes.pictures(body)
    assert messages[0]["content"] == writer.WRITE_SYSTEM
    user = messages[1]["content"]
    target = int(re.search(r"About (\d+) words", user).group(1))  # type: ignore[union-attr]
    facts = re.findall(r"^(f\d+) \([^)]*\): (.*)$", user, re.M)
    sentences = [f"{quote.rstrip('.')} [{fact_id}]." for fact_id, quote in facts]
    want = target if len(messages) > 2 else target // 2
    while sum(len(s.split()) for s in sentences) < want:
        sentences.append(FILLER)
    paragraphs = [" ".join(sentences[i : i + 2]) for i in range(0, len(sentences), 2)]
    return "\n\n".join(paragraphs)


async def _at_draft(conn: psycopg.AsyncConnection, post_id: int | None = None) -> int:
    """A post (POST_ID, or a new one) at the draft stage, its brief and outline done."""
    if post_id is None:
        post_id = await jobs.create(
            conn, brand="acme", topic="Sattu for summer: benefits and 5 recipes", language="en",
            target_words=1500,
        )  # fmt: skip
    made = _outline()
    rows = [
        ("research", fakes.brief().model_dump(mode="json")),
        ("outline", made.model_dump(mode="json")),
        ("approve_outline", {"approved": True, "by": "person"}),
    ]
    for stage, output in rows:
        await conn.execute(
            "INSERT INTO stage_runs (post_id, stage, finished_at, output)"
            " VALUES (%s, %s, now(), %s)",
            (post_id, stage, Jsonb(output)),
        )
    await conn.execute("UPDATE posts SET stage = 'draft' WHERE post_id = %s", (post_id,))
    return post_id


async def test_the_worker_writes_the_draft_and_the_post_goes_on_to_the_scorecard(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests: list[dict] = []
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=model)
    )
    post_id = await _at_draft(conn)

    await worker.run(settings, DRAFTING, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("score", "queued")
    checked = await pipeline.drafted(conn, post_id)
    d = checked.draft
    # Every part half its share at first: the post was half its length, so the parts furthest
    # short were asked again, and the post landed within 10%.
    assert abs(d.words - 1500) <= 150
    again = [p.key for p in d.parts if p.asked_again]
    checks = [r for r in requests if r["gateway"]["feature"] == "checker"]
    requests = [r for r in requests if r["gateway"]["feature"] == "writer"]
    assert again and len(requests) == 11 + len(again)
    # Then the fact-checker and the claim-checker, once per part each: the writer's sentences
    # copy their quotes, so every cited one is supported; the filler isn't a fact; nothing is
    # risky, so nothing is written again.
    assert len(checks) == 22
    assert not checked.claim_check.risky and checked.passed and len(checked.rounds) == 1
    assert {c.verdict for c in checked.fact_check.checks} == {"supported", "not_a_fact"}
    assert all(p.cited == p.planned for p in d.parts)
    assert not [i for i in d.issues if i.kind in ("number", "figure", "script")]
    first = requests[0]
    assert first["gateway"]["feature"] == "writer"
    assert (first["temperature"], first["seed"]) == (writer.TEMPERATURE, writer.SEED)
    asked = requests[11]["messages"]
    assert asked[2]["role"] == "assistant" and asked[3]["content"].startswith("That is ")
    cur = await conn.execute(
        "SELECT step, prompt, prompt_version FROM model_calls WHERE post_id = %s"
        " AND prompt = 'write' ORDER BY call_id",
        (post_id,),
    )
    calls = await cur.fetchall()
    assert calls[0] == ("write:intro", "write", writer.WRITE_VERSION)
    assert [c[0] for c in calls[11:]] == [f"length:{k}" for k in again]

    assert await cli._draft(conn, post_id, as_markdown=False, with_sources=False) == 0
    out = capsys.readouterr().out
    assert f"words:   {d.words} of 1500 (1350-1650)" in out
    assert "supported (100%; the spec's target 95%)" in out
    assert "(not independent of the writer)" in out  # the fake answers as one model
    assert await cli._draft(conn, post_id, as_markdown=False, with_sources=True) == 0
    out = capsys.readouterr().out
    assert 'f3 [site1.test, tier 1] "Sattu gives 20.6 g of protein per 100 g."' in out
    assert await cli._draft(conn, post_id, as_markdown=True, with_sources=False) == 0
    assert checked.pictures is not None  # the post as published: its pictures in their places
    assert capsys.readouterr().out == images.place(d.markdown, checked.pictures)


async def test_a_rerun_asks_the_model_nothing_again(conn: psycopg.AsyncConnection) -> None:
    post_id = await _at_draft(conn)
    post = await jobs.claim(conn, ["draft"], lease_s=60, max_attempts=3)
    assert post is not None and post.post_id == post_id
    requests: list[dict] = []
    ctx = jobs.StageContext(conn, post, fakes.fake_gateway(requests, reply=model), _settings())
    first = await writer.write(ctx)
    asked = len(requests)
    again = await writer.write(ctx)  # after a crash
    assert again == first and len(requests) == asked


async def test_the_writer_uses_a_persons_edit_of_the_outline(
    conn: psycopg.AsyncConnection,
) -> None:
    post_id = await _at_draft(conn)
    edited = _outline().model_copy(
        update={"faq": [], "made_by": "person"}
    )  # the person took the FAQ out
    await conn.execute(
        "UPDATE stage_runs SET output = %s WHERE post_id = %s AND stage = 'approve_outline'",
        (Jsonb({"approved": True, "by": "person", "outline": edited.model_dump()}), post_id),
    )
    post = await jobs.claim(conn, ["draft"], lease_s=60, max_attempts=3)
    assert post is not None
    requests: list[dict] = []
    ctx = jobs.StageContext(conn, post, fakes.fake_gateway(requests, reply=model), _settings())
    d = await writer.write(ctx)
    assert d.outline_by == "person" and not [p for p in d.parts if p.kind == "faq"]
    assert "Frequently asked questions" not in d.markdown


def _settings() -> Settings:
    return Settings(gateway_api_key="unused")  # pyright: ignore[reportCallIssue, reportArgumentType]


# Evals


def test_a_draft_is_scored_against_the_f4_checks() -> None:
    made = _outline()
    research = fakes.brief()

    def at_share(p: writer.Part) -> str:  # as if asked again: each part at its share
        sent = writer.messages(p, made, research, fakes.profile())
        return model({"messages": [*sent, {}, {}]})

    written = [writer.build(p, at_share(p), "stop", research) for p in writer.parts(made)]
    d = writer.assemble(made, written, research, fakes.profile())
    scores = evals.score_draft(d)
    assert set(scores["checks"]) == set(evals.DRAFT_CHECKS)
    failed = [c for c, ok in scores["checks"].items() if not ok]
    # The filler never uses the keyword; every other check passes.
    assert failed == ["keyword_first"]
    assert scores["planned_facts"] == scores["facts_cited"] and scores["gaps"] == 0
    assert json.dumps(scores)  # saved in evals/runs as JSON
