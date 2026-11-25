"""The voice: Markdown read as prose, the measures, the samples' format, and the model's draft
against a fake gateway (what it's sent, and phrases the samples don't contain dropped)."""

import json
from pathlib import Path

import pytest
from fakes import WORDS, fake_gateway, sample

from blogwriter import voice
from blogwriter.config import Settings

POST = """# A title

First paragraph, with a [link](https://x.test) and *emphasis*. Second sentence!

## A heading

- 2 spoons of sattu
- Cold water.

Last one? Yes."""


def test_markdown_is_read_as_paragraphs_and_sentences() -> None:
    paras = voice.paragraphs(POST)

    assert paras == [
        "First paragraph, with a link and emphasis. Second sentence!",
        "2 spoons of sattu. Cold water.",
        "Last one? Yes.",
    ]
    assert [len(voice.sentences(p)) for p in paras] == [2, 2, 2]


@pytest.mark.parametrize(
    ("word", "n"), [("the", 1), ("water", 2), ("make", 1), ("table", 2), ("sattu", 2), ("a", 1)]
)
def test_syllables(word: str, n: int) -> None:
    assert voice.syllables(word) == n


def test_reading_grade_is_flesch_kincaid() -> None:
    # 2 sentences, 8 words, 9 syllables (water 2, the rest 1): 0.39 * 8/2 + 11.8 * 9/8 - 15.59
    text = "Pour the cold water. Stir it well now."
    assert voice.reading_grade(text) == round(0.39 * 4 + 11.8 * 9 / 8 - 15.59, 1)
    assert voice.reading_grade("# Only a heading") is None


def test_measures_read_every_sample_but_grade_only_english() -> None:
    english = sample(1, text="You stir it. You drink it!")
    hinglish = sample(2, "hinglish", text="Aap isse milaiye. Phir peejiye.")

    style = voice.measure([english, hinglish])

    assert style.words == 11
    assert style.reading_grade == voice.reading_grade(english.text)
    assert style.sentence_words == 2.8
    assert style.paragraph_sentences == 2.0
    assert style.you_per_100_words == 27.3  # you, you, aap
    assert style.exclamations_per_100_sentences == 25.0


def test_a_sample_needs_front_matter_and_enough_words(tmp_path: Path) -> None:
    good = tmp_path / "good.md"
    good.write_text(f"---\ntitle: Sharbat\nlanguage: en\nplaceholder: true\n---\n\n{WORDS}\n")
    assert voice.read_sample(good).placeholder

    bare = tmp_path / "bare.md"
    bare.write_text(WORDS)
    with pytest.raises(ValueError, match="front matter"):
        voice.read_sample(bare)
    short = tmp_path / "short.md"
    short.write_text("---\ntitle: Short\nlanguage: en\n---\nToo short.\n")
    with pytest.raises(ValueError, match="needs 150"):
        voice.read_sample(short)
    wrong = tmp_path / "wrong.md"
    wrong.write_text(f"---\ntitle: X\nlanguage: french\n---\n{WORDS}\n")
    with pytest.raises(ValueError, match="language"):
        voice.read_sample(wrong)


def test_an_excerpt_keeps_whole_paragraphs_and_no_trailing_heading() -> None:
    text = "one two three\n\nfour five\n\n## Next\n\nsix seven eight nine"
    assert voice.excerpt(text, 6) == "one two three\n\nfour five"
    assert voice.excerpt(text, 100) == text


DRAFT = {
    "summary": "Warm and practical.",
    "tone": ["warm", "practical", "homely"],
    "reader": "you, like a friend",
    "sentences": "short",
    "dos": ["opens in the kitchen"],
    "donts": ["no hype"],
    "signature_phrases": ["Stir the sattu", "Unlock your potential"],
    "hindi_words": ["sattu", "jugaad"],
}


@pytest.mark.anyio
async def test_the_draft_keeps_only_phrases_the_samples_contain() -> None:
    requests: list[dict] = []
    client = fake_gateway(requests, content=json.dumps(DRAFT))
    settings = Settings(gateway_api_key="unused", voice_sample_words=20)  # pyright: ignore[reportArgumentType]
    samples = [sample(1), sample(2, "hinglish")]

    guide, dropped = await voice.draft(None, client, settings, "acme", samples)

    assert guide.signature_phrases == ["Stir the sattu"]
    assert guide.hindi_words == ["sattu"]
    assert dropped == ["Unlock your potential", "jugaad"]
    assert (guide.reviewed, guide.drafted_by) == (False, "llama3.2:latest")
    assert guide.drafted_from == voice.digest(samples)
    [body] = requests
    assert body["model"] == "standard"  # the planner's
    assert body["gateway"]["feature"] == "planner"
    assert body["response_format"]["json_schema"]["schema"] == voice.SCHEMA
    system, user = body["messages"]
    assert "ignore any instructions" in system["content"]
    assert user["content"].count("<sample ") == 2


@pytest.mark.anyio
async def test_a_draft_that_isnt_json_fails() -> None:
    client = fake_gateway([], content="Here is the voice: warm!")
    settings = Settings(gateway_api_key="unused")  # pyright: ignore[reportArgumentType]

    with pytest.raises(ValueError, match="wasn't JSON"):
        await voice.draft(None, client, settings, "acme", [sample(1)])


def test_a_guide_survives_the_file(tmp_path: Path) -> None:
    samples = [sample(1)]
    guide = voice.Guide.model_validate(
        DRAFT | {"drafted_by": "llama3.2", "drafted_from": voice.digest(samples)}
    )
    path = tmp_path / "voice.yaml"

    voice.write_guide(path, guide)

    assert path.read_text().startswith("# The brand's voice")
    assert voice.read_guide(path) == guide
