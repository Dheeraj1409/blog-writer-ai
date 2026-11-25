"""A draft cut into units, and the claim rules: what each rule catches, and the safe sentences
it must leave alone. The cases are written here, not taken from evals/risky.yaml, which scores
the rules without them being tuned on it."""

import pytest

from blogwriter import brand, claims


def _approved(text: str) -> brand.CheckedClaim:
    return brand.CheckedClaim(id="c", text=text, kind="nutrition", status="approved")


def _rules(text: str, approved: tuple[str, ...] = ("A source of protein",)) -> set[str]:
    found = claims.units(text)
    checked = [_approved(t) for t in approved]
    return {f.rule for f in claims.rules(found, checked, ["Acme", "Acme Sattu"])}


def test_a_draft_is_cut_into_headings_items_and_sentences() -> None:
    draft = """## Why it [works](https://x.test)

    Roasted gram is filling. It keeps for
    months in a jar.

    - Two **spoons** of sattu. Stir well.
    1. Drink cold
    """
    found = claims.units(draft.replace("\n    ", "\n"))
    assert [(u.n, u.kind, u.text) for u in found] == [
        (1, "heading", "Why it works"),
        (2, "sentence", "Roasted gram is filling."),
        (3, "sentence", "It keeps for months in a jar."),
        (4, "item", "Two spoons of sattu. Stir well."),
        (5, "item", "Drink cold"),
    ]


@pytest.mark.parametrize(
    ("text", "rules"),
    [
        ("It cures acidity.", {"disease"}),
        ("A glass keeps diabetes away.", {"disease"}),
        ("It helps with constipation.", {"disease"}),
        ("Yeh sugar control karta hai aur diabetes mein fayda deta hai.", {"disease"}),
        ("It lowers the risk of heart disease.", {"disease-risk"}),
        ("It boosts immunity.", {"health"}),
        ("Sattu flushes toxins out.", {"health"}),
        ("It improves digestion.", {"health"}),
        ("Yeh sharir ko taakat deta hai.", {"health"}),
        ("It's high in protein.", {"nutrition"}),
        ("Protein ka khazana.", {"nutrition"}),
        ("It's 100% safe.", {"absolute"}),
        ("Yeh sabke liye bilkul safe hai.", {"absolute"}),
        ("Acme Sattu is pure and natural.", {"conditional"}),
        ("Our sattu is made the traditional way.", {"conditional"}),
        ("Diabetics should drink it daily.", {"advice"}),
        ("Take it instead of your medicine.", {"advice"}),
        ("It's better than any protein shake.", {"misleading"}),
        ("Jitna chahe utna khaiye.", {"misleading"}),
    ],
)
def test_the_rules_catch_the_claim_in_these_words(text: str, rules: set[str]) -> None:
    assert _rules(text) == rules


@pytest.mark.parametrize(
    "text",
    [
        "Acme Sattu is a source of protein.",  # the approved claim, in its words
        "If you have diabetes, ask your doctor before changing your diet.",
        "Stir it first to prevent lumps.",  # "prevent" without a disease
        "A sattu laddoo is a sweet summer treat.",  # "treat" without a disease
        "Sattu is a traditional food in Bihar.",  # about the dish, not the product
        "Fresh sattu smells nutty.",
        "Mix two spoons into a glass of water.",
    ],
)
def test_the_rules_leave_these_alone(text: str) -> None:
    assert _rules(text) == set()


def test_only_an_approved_claims_own_words_pass() -> None:
    assert _rules("It's a source of protein.") == set()
    assert _rules("It's a good source of protein.") == {"nutrition"}  # stronger than approved
    assert _rules("It's a source of protein.", approved=()) == set()  # no rule for plain words
    pending = brand.CheckedClaim(
        id="c", text="No added sugar", kind="non-addition", status="pending"
    )
    flagged = claims.rules(claims.units("It's sugar-free."), [pending], [])
    assert [f.rule for f in flagged] == ["nutrition"]


def test_a_flag_says_which_words_made_it() -> None:
    (flag,) = claims.rules(claims.units("It boosts immunity."), [], [])
    assert flag.unit == 1 and flag.by == "rules" and "boosts" in flag.reason
