"""The scorecard (F7): links counted in and out, the reading level (a grade for English, sentence
length for Hinglish), claim safety over the text the claim-checker never read and failing closed,
the fixes (the ones before publishing first, the writer's prompt left in the text found); the
voice judge's call (the samples and the post as data, its own sample never shown with it), its
excerpt, its audit, the style beside it; the stage through the worker to the final approval, a
rerun that asks nothing again, the CLI and an approval refused until --anyway; the voice set run
and re-scored."""

import argparse
from pathlib import Path

import fakes
import psycopg
import pytest
import yaml
from test_writer import _at_draft
from test_writer import model as writer_model

from blogwriter import cli, evals, gateway, jobs, pipeline, scorecard, voice, voicematch, worker
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio


def model(body: dict) -> str:
    """The writer, the checkers and the pictures as in test_writer; the judge is fakes.judge."""
    if body.get("gateway", {}).get("feature") == "judge":
        return fakes.judge(body)
    return writer_model(body)


# Code's checks


def test_links_are_counted_in_and_out_and_images_are_not_links() -> None:
    md = (
        "See [the brand](https://acme.test/blog/older-post) and [this](/recipes).\n\n"
        "A fact ([site1.test](https://www.site1.test/a#:~:text=x)), another"
        " ([site2.test](https://site2.test/b)), again ([site1.test](https://site1.test/c)).\n\n"
        "![Sattu in a bowl](sattu-for-summer-bowl.jpg)\n\n"
        "**[Try Acme Sattu](https://acme.test/sattu)**"
    )
    links = scorecard.count_links(md, fakes.profile())
    assert (links.internal, links.external, links.sites) == (3, 3, ["site1.test", "site2.test"])


def test_reading_level_is_a_grade_in_english_and_sentence_length_in_hinglish() -> None:
    brand_style = voice.measure([fakes.sample(1)])
    plain = "We stir the sattu. We drink it cold. It is good on hot days."
    hard = (
        "Notwithstanding considerable methodological heterogeneity, investigators characterised"
        " the nutritional composition of traditionally processed leguminous flours extensively."
    )
    english = scorecard.readability(voicematch.style(plain, "en"), brand_style)
    assert english.passed and english.found.startswith("grade ")
    assert not scorecard.readability(voicematch.style(hard, "en"), brand_style).passed
    long = " ".join(["Garmi mein sattu ka sharbat bahut achha lagta hai aur"] * 3) + "."
    hinglish = scorecard.readability(voicematch.style(long, "hinglish"), brand_style)
    assert not hinglish.passed and "no grade for Hinglish" in hinglish.found


# The voice judge's call


def test_the_judge_compares_with_samples_never_its_own_and_the_post_language_first() -> None:
    samples = [fakes.sample(3, "hinglish"), fakes.sample(1), fakes.sample(2)]
    assert [s.file for s in voicematch.references(samples, "en", 2)] == ["01.md", "02.md"]
    assert [s.file for s in voicematch.references(samples, "hinglish", 2)] == ["03.md", "01.md"]
    assert [s.file for s in voicematch.references(samples, "en", 2, "01.md")] == ["02.md", "03.md"]


def test_the_call_puts_the_samples_and_the_post_in_data_blocks() -> None:
    paragraphs = "\n\n".join(["Stir it into a little water first, then top up the glass."] * 12)
    samples = [fakes.sample(1, text=paragraphs), fakes.sample(2)]
    guide = fakes.guide(samples, summary="Warm, like a friend in the kitchen.")
    sent = voicematch.messages(
        "Stir it in. Drink it cold.", "en", samples, name="Acme Foods", audience="home cooks",
        guide=guide, sample_words=20,
    )  # fmt: skip
    system, user = sent[0]["content"], sent[1]["content"]
    assert system == voicematch.JUDGE_SYSTEM and "PAGE START" in system  # the data rule
    assert user.count("PAGE START") == 3 and "id=post" in user and "id=sample-2" in user
    assert "Warm, like a friend in the kitchen." in user  # a reviewed guide goes in
    unreviewed = fakes.guide(samples, reviewed=False, summary="A model's guess.")
    sent = voicematch.messages(
        "Stir it in.", "en", samples, name="Acme Foods", audience="home cooks", guide=unreviewed,
        sample_words=20,
    )  # fmt: skip
    assert "A model's guess." not in sent[1]["content"]
    # A sample is an excerpt of about SAMPLE_WORDS: whole paragraphs.
    shown = user.split("id=sample-1")[1].split("PAGE END")[0].split("\n", 1)[1]
    assert shown.strip() == "Stir it into a little water first, then top up the glass."


def test_the_excerpt_keeps_the_opening_and_the_closing_first_in_the_posts_order() -> None:
    sections = ["Opening words here."] + [
        f"## Part {i}\n\n" + " ".join(["word"] * 30) for i in range(1, 7)
    ]
    sections.append("## Closing\n\nThe last words.")
    md = "\n\n".join(sections)
    shown = voicematch.excerpt(md, 80)
    assert shown.startswith("Opening words here.") and shown.endswith("The last words.")
    assert shown.index("## Part 1") < shown.index("## Closing")
    assert "## Part 6" in shown and "## Part 3" not in shown
    assert voicematch.excerpt("Short.", 80) == "Short."


def test_the_audit_drops_quotes_the_post_lacks_and_scores_the_share_of_sentences() -> None:
    post = "We stir it slowly. It tastes of home!"
    data = {
        "unlike": [
            {"quote": "“It tastes of home!”", "why": "loud"},
            {"quote": "It cures everything.", "why": "made up"},
        ],
        "like": [{"quote": "we stir it slowly", "why": "calm"}],
        "post_voice": "calm, then loud",
        "share": "a few",
    }
    v = voicematch.audit(data, post)
    assert (v.score, v.dropped, v.post_voice) == (4, 1, "calm, then loud")
    assert [q.quote for q in v.unlike] == ["It tastes of home!"]
    assert [q.quote for q in v.like] == ["we stir it slowly"]
    assert voicematch.audit(data | {"share": "all"}, post).score == 1
    for bad in ("some", 4, True, None):
        assert voicematch.audit(data | {"share": bad}, post).score is None
    assert voicematch.audit(None, post) == voicematch.Verdict(
        score=None, unlike=[], like=[], dropped=0
    )


def test_style_far_from_the_brands_is_noted() -> None:
    brand_style = voice.Style(
        words=900, reading_grade=4.0, sentence_words=10.0, paragraph_sentences=2.0,
        you_per_100_words=2.0, exclamations_per_100_sentences=0.0,
    )  # fmt: skip
    draft = brand_style.model_copy(
        update={"sentence_words": 16.0, "you_per_100_words": 0.5,
                "exclamations_per_100_sentences": 12.0, "paragraph_sentences": 3.5}
    )  # fmt: skip
    notes = voicematch.style_notes(draft, brand_style)
    assert len(notes) == 4 and notes[0].startswith("sentences average 16 words")
    assert voicematch.style_notes(brand_style, brand_style) == []


# The stage


async def _drafted(conn: psycopg.AsyncConnection, settings: Settings, requests: list) -> int:
    post_id = await _at_draft(conn)
    await worker.run(settings, {"draft": pipeline.draft}, drain=True)
    del requests[:]
    return post_id


async def test_the_worker_scores_the_draft_and_the_post_waits_for_its_final_approval(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests: list[dict] = []
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=model)
    )
    post_id = await _drafted(conn, settings, requests)

    await worker.run(settings, pipeline.RUNNERS, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("approve_final", "waiting")
    card = await pipeline.scored(conn, post_id)
    # One call, the judge's: everything else is code.
    assert [r["gateway"]["feature"] for r in requests] == ["judge"]
    sent = requests[0]["messages"][1]["content"]
    assert "[f1]" not in sent and "](http" not in sent  # the post as a reader reads it
    assert card.voice.score == 5 and card.voice.dropped == 1
    assert card.voice.samples == ["01.md", "02.md"] and not card.voice.independent
    assert [c.name for c in card.checks] == list(scorecard.SEO_CHECKS)
    failed = {c.name for c in card.checks if not c.passed}
    # The fake writer never uses the keyword in the opening or the alt text, writes none of the
    # related keywords, cites 2 of the brief's 3 sources, and the brand's site gets only the
    # call to action.
    assert failed == {"keyword_first", "keywords", "links_out", "links_in", "images"}
    assert card.check("links_out").found == "12 links to 2 sites"
    assert card.claim_safety.passed and card.support == 1.0
    # Before publishing: the placeholder pictures; then the failed checks, in the checklist's
    # order.
    assert [f.where for f in card.must] == ["pictures"]
    assert [f.where for f in card.fixes[1:]] == ["SEO"] * 5
    assert card.fixes[1].what.startswith("the main keyword in the first paragraph: not in it")

    # Run again: the judge's reply is a saved step.
    await conn.execute(
        "UPDATE posts SET stage = 'score', state = 'queued' WHERE post_id = %s", (post_id,)
    )
    await conn.execute(
        "UPDATE stage_runs SET finished_at = NULL, output = NULL"
        " WHERE post_id = %s AND stage = 'score'",
        (post_id,),
    )
    await worker.run(settings, pipeline.RUNNERS, drain=True)
    assert len(requests) == 1 and await pipeline.scored(conn, post_id) == card

    assert await cli._score(conn, post_id) == 0
    out = capsys.readouterr().out
    assert "SEO checklist: 6 of 11 (55%; the spec's target 90%)" in out
    assert "voice match: 5 of 5" in out and "(not independent of the writer)" in out
    assert "claim safety: pass" in out and "MUST pictures: placeholders" in out

    # The final approval waits for the fixes before publishing, or a person's --anyway.
    args = argparse.Namespace(post_id=post_id, outline=None, anyway=False)
    assert await cli._approve(settings, args) == 1
    assert "1 fixes before publishing" in capsys.readouterr().err
    post = await jobs.get(conn, post_id)
    assert post is not None and post.stage == "approve_final"
    assert await cli._approve(settings, argparse.Namespace(**{**vars(args), "anyway": True})) == 0
    cur = await conn.execute(
        "SELECT output FROM stage_runs WHERE post_id = %s AND stage = 'approve_final'", (post_id,)
    )
    (approval,) = await cur.fetchone()  # type: ignore[misc]
    assert approval["anyway"][0]["where"] == "pictures"


async def test_claim_safety_reads_what_the_checker_never_did_and_fails_closed(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[dict] = []
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=model)
    )
    post_id = await _drafted(conn, settings, requests)
    checked = await pipeline.drafted(conn, post_id)
    profile = fakes.profile()
    assert scorecard.claim_safety(checked, profile, checked.pictures, checked.draft.markdown).passed

    d = checked.draft.model_copy(update={"title": "Sattu cures acidity"})
    pictures = checked.pictures
    assert pictures is not None
    p = pictures.pictures[1].model_copy(update={"caption": "Boosts immunity in a glass"})
    pictures = pictures.model_copy(update={"pictures": [pictures.pictures[0], p]})
    changed = checked.model_copy(update={"draft": d})
    safety = scorecard.claim_safety(changed, profile, pictures, d.markdown)
    assert not safety.passed
    assert [e.split(":")[0] for e in safety.elsewhere] == ["title", "section-1 caption"]

    # A sentence the claim-checker gave no verdict for fails it too.
    silent = checked.claim_check.model_copy(update={"unchecked": 2})
    safety = scorecard.claim_safety(
        checked.model_copy(update={"claim_check": silent}), profile, None, d.markdown
    )
    assert (safety.passed, safety.unchecked) == (False, 2)


async def test_the_writers_prompt_left_in_the_text_is_a_fix_before_publishing(
    conn: psycopg.AsyncConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[dict] = []
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=model)
    )
    post_id = await _drafted(conn, settings, requests)
    checked = await pipeline.drafted(conn, post_id)
    leftover = "Sattu is old. [f3 (site): the source's words] It keeps well.\n\n"
    d = checked.draft.model_copy(update={"markdown": leftover + checked.draft.markdown})
    verdict = voicematch.Verdict(score=2, unlike=[], like=[], dropped=0)
    v = voicematch.assemble(verdict, ["judge"], ["writer"], [], "", "", "en", fakes.profile())
    card = scorecard.score(
        checked.model_copy(update={"draft": d}), fakes.brief(), fakes.profile(), None, v
    )
    assert ("the post", "[f3 (site): the source's words]") in [
        (f.where, f.sentence) for f in card.must
    ]
    assert not card.check("images").passed  # no pictures: drafted before images were built
    assert any(f.where == "voice" and f.what.startswith("scored 2 of 5") for f in card.fixes)
    assert all(f.must for f in card.fixes[: len(card.must)])
    summary = evals._score_summary(
        [evals.score_card(card) | {"minutes": 0.1, "calls": 1, "failed_calls": 0,
                                   "tokens_in": 9, "tokens_out": 3}]
    )  # fmt: skip
    assert summary["voice_mean"] == 2 and summary["claim_safety_passed"] == 1
    assert set(summary["checks"]) == set(scorecard.SEO_CHECKS)


# The voice set


def _voice_set(tmp_path: Path) -> tuple[evals.VoiceSet, Path]:
    data = {
        "brand": "Acme Foods",
        "audience": "home cooks",
        "items": [
            {"id": "a-sample", "language": "en", "kind": "sample", "human": 5,
             "text": "We stir it slowly. It tastes of home."},
            {"id": "a-near", "language": "en", "kind": "near", "of": "a-sample", "human": 4,
             "text": "We stir it slowly. Amazing!"},
            {"id": "a-far", "language": "en", "kind": "far", "of": "a-sample", "human": 1,
             "text": "AMAZING! Buy now! Best ever! Don't wait!"},
            {"id": "b-sample", "language": "en", "kind": "sample",
             "text": "Keep a jar on the shelf. Try one thing this week!"},
            {"id": "b-near", "language": "en", "kind": "near", "of": "b-sample",
             "text": "Keep a jar on the shelf. Try one thing this week."},
            {"id": "b-far", "language": "en", "kind": "far", "of": "b-sample",
             "text": "Wow! Shelf! Jar! Week!"},
        ],
    }  # fmt: skip
    path = tmp_path / "voice.yaml"
    path.write_text(yaml.safe_dump(data))
    return evals.load_voice(path), path


async def test_the_voice_set_runs_through_the_judge_and_is_scored_again_for_nothing(
    tmp_path: Path,
) -> None:
    voices, path = _voice_set(tmp_path)
    requests: list[dict] = []
    client = fakes.fake_gateway(requests, reply=fakes.judge)
    s = Settings(gateway_api_key="unused")  # pyright: ignore[reportCallIssue, reportArgumentType]
    run = await evals.run_voice(None, client, "pro", "voice-test", voices, s, path)

    assert len(requests) == 6 and all(r["temperature"] == 0 for r in requests)
    # A sample is judged against the other samples, never itself; a rewrite never against the
    # sample it rewrites.
    first = requests[0]["messages"][1]["content"]
    assert "Keep a jar on the shelf" in first and first.count("We stir it slowly") == 1
    judged = {i["id"]: i["judge"] for i in run["items"]}
    assert judged == {"a-sample": 5, "a-near": 4, "a-far": 1, "b-sample": 4, "b-near": 5,
                      "b-far": 1}  # fmt: skip
    s1 = run["summary"]
    # b's sample has an "!" its near rewrite lacks: one pair reversed.
    assert (s1["pairs"], s1["ordered"], s1["reversed"], s1["ties"]) == (6, 0.833, 1, 0)
    assert s1["mean_by_kind"]["far"] == 1 and s1["dropped_quotes"] == 6
    assert (s1["rated"], s1["within_1"], s1["exact"], s1["bias"]) == (3, 1.0, 1.0, 0)

    again = evals.rescore_voice(run, voices, path)
    assert again["summary"] == s1 and len(requests) == 6
    with pytest.raises(ValueError, match="another voice-match prompt"):
        evals.rescore_voice(run | {"versions": {"voice-match": ["0"]}}, voices, path)
    path.write_text(path.read_text() + "\n# changed\n")
    with pytest.raises(ValueError, match="changed since"):
        evals.rescore_voice(run, voices, path)


def test_a_rewrite_names_a_sample_of_the_set() -> None:
    item = {"id": "x-near", "language": "en", "kind": "near", "text": "t"}
    with pytest.raises(ValueError, match="names its sample"):
        evals.VoiceSet.model_validate({"brand": "b", "audience": "a", "items": [item]})
    with pytest.raises(ValueError, match="isn't a sample"):
        evals.VoiceSet.model_validate(
            {"brand": "b", "audience": "a", "items": [item | {"of": "nope"}]}
        )


def test_the_committed_voice_set_has_a_near_and_a_far_rewrite_of_each_sample() -> None:
    voices = evals.load_voice()
    samples = [i for i in voices.items if i.kind == "sample"]
    assert len(samples) == 4 and len(voices.pairs()) == 12
    for s in samples:
        kinds = sorted(i.kind for i in voices.items if i.of == s.id)
        assert kinds == ["far", "near"]
        assert all(i.language == s.language for i in voices.items if i.of == s.id)
