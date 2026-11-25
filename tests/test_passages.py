"""Page text in sentences and passages: offsets that give back the page's own words, sentence
ends that aren't fooled by abbreviations and decimals, PDF lines joined, reference lists left
out, and the passages picked for a model."""

import pytest

from blogwriter import passages
from blogwriter.passages import Subject


def _texts(text: str, fmt: str | None = None) -> list[str]:
    return [s.text for s in passages.sentences(text, fmt)]


def test_each_sentence_is_the_page_text_at_its_offsets() -> None:
    text = "Sattu is roasted gram flour.  It keeps for months!\nIs it filling? Yes."
    sents = passages.sentences(text)

    assert [s.n for s in sents] == [1, 2, 3, 4]
    assert [s.text for s in sents] == [
        "Sattu is roasted gram flour.",
        "It keeps for months!",
        "Is it filling?",
        "Yes.",
    ]
    for s in sents:
        assert passages.quote(text, s.start, s.end) == s.text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Dr. Rao measured it. It was high.", ["Dr. Rao measured it.", "It was high."]),
        ("Grains, e.g. barley, are used. Then.", ["Grains, e.g. barley, are used.", "Then."]),
        ("It has 20.6 g of protein. Fat is low.", ["It has 20.6 g of protein.", "Fat is low."]),
        ("Protein is 22 g per 100 g. That helps.", ["Protein is 22 g per 100 g.", "That helps."]),
        ("Add 5g. Then stir.", ["Add 5g.", "Then stir."]),
        ("Rich in vitamin C. It helps.", ["Rich in vitamin C.", "It helps."]),
        ("Shaikh et al. (2021) found it. Yes.", ["Shaikh et al. (2021) found it.", "Yes."]),
        ("Mix it well. then drink.", ["Mix it well. then drink."]),  # not a sentence start
        ('"Drink it cold." She said so.', ['"Drink it cold."', "She said so."]),
    ],
)
def test_sentence_ends(text: str, expected: list[str]) -> None:
    assert _texts(text) == expected


def test_a_web_page_has_a_paragraph_per_line() -> None:
    """trafilatura puts each heading, paragraph and list item on a line of its own."""
    text = "Benefits of sattu\nIt is filling\n| Protein | 25 g |"
    assert _texts(text, "html") == ["Benefits of sattu", "It is filling", "| Protein | 25 g |"]


def test_a_pdfs_lines_are_joined_into_sentences() -> None:
    text = (
        "Pulses are a rich source of\nprotein and fibre. Roasted\ngram is one of them.\n"
        "Table 3:\nEnergy 360 kcal\n\nA new page starts here"
    )
    sents = passages.sentences(text, "pdf")

    assert [s.text for s in sents] == [
        "Pulses are a rich source of protein and fibre.",
        "Roasted gram is one of them.",
        "Table 3:",
        "Energy 360 kcal",
        "A new page starts here",
    ]
    assert text[sents[0].start : sents[0].end] == "Pulses are a rich source of\nprotein and fibre."


def test_a_long_sentence_is_cut_into_pieces() -> None:
    text = " ".join(f"w{i}" for i in range(100))  # a table run together: no full stops
    pieces = passages.sentences(text)
    assert [s.words for s in pieces] == [40, 40, 20]
    assert " ".join(s.text for s in pieces) == text


def test_a_reference_list_at_the_end_is_left_out() -> None:
    body = "Sattu is roasted gram flour. " * 20
    text = f"{body}\nReferences\nKumar A. Sattu mix quality. J Food Sci. 2021."
    assert all("Kumar" not in s for s in _texts(text))
    # A "References" heading early on is a section, not the list at the end.
    early = f"References\n{body}"
    assert len(_texts(early)) == 21


def test_terms_are_singular_without_stop_words() -> None:
    assert passages.terms("Is sattu good for the kidneys? 5 recipes, berries & boxes") == [
        "sattu",
        "kidney",
        "recipe",
        "berry",
        "box",
    ]


def test_a_subject_is_named_by_whole_words_and_plurals() -> None:
    subject = Subject(["sattu", "Bengal  gram", "chickpea", ""])
    assert subject.names == ("sattu", "bengal gram", "chickpea")
    assert subject.named_in("Roasted Bengal\ngram flour")
    assert subject.named_in("Chickpeas are pulses")
    assert subject.named_in("https://example.test/sattu-recipes")
    assert not subject.named_in("Satsumas are citrus")
    assert not subject.named_in("sattuflour")
    assert not Subject([]).named_in("sattu")


def _page(*paragraphs: str) -> list[passages.Sentence]:
    return passages.sentences("\n".join(paragraphs), "html")


def test_best_picks_passages_about_the_subject_that_match_the_query() -> None:
    sents = _page(
        "Our shop ships across India. Free delivery on orders above 500 rupees. " * 4,
        "Sattu has 20 g of protein per 100 g and plenty of fibre. " * 3,
        "Protein and fibre keep you full, a study of pulses found. " * 3,  # no subject
        "Sattu drink is made with water, salt and lemon in summer. " * 3,
    )
    query = ["sattu protein", "sattu drink summer", "is sattu high in fibre"]

    picked = passages.best(sents, query, Subject(["sattu"]), 2)

    texts = [" ".join(sents[i].text for i in w) for w in picked]
    assert len(texts) == 2
    assert "20 g of protein" in texts[0] and "lemon in summer" in texts[1]  # page order


def test_best_finds_nothing_on_a_page_that_never_names_the_subject() -> None:
    sents = _page("Protein and fibre in pulses keep you full in summer. " * 10)
    assert passages.best(sents, ["sattu protein summer"], Subject(["sattu"]), 3) == []


def test_best_needs_two_of_the_querys_words() -> None:
    sents = _page("Sattu was sold at the fair. " * 5)
    assert passages.best(sents, ["sattu protein"], Subject(["sattu"]), 3) == []


def test_the_excerpt_numbers_each_sentence_and_marks_skips() -> None:
    sents = _page("One sattu.", "Two sattu.", "Three sattu.", "Four sattu.")
    excerpt = passages.excerpt(sents, [range(0, 1), range(2, 4)])
    assert excerpt == "s1: One sattu.\n...\ns3: Three sattu.\ns4: Four sattu."
