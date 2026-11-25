"""The brief's fact records: links that open the page at the quote, and verify(), which holds
every quote to the saved page text."""

from blogwriter import brief, web
from blogwriter.brief import Brief, Fact, Source, Usage


def test_a_web_pages_link_opens_it_at_the_quote() -> None:
    url = "https://pmc.test/a"
    short = brief.link(url, "Sattu has 20 g of protein.", "html", None)
    long = brief.link(
        url, "Roasted gram, a low-cost pulse, gives 20 g of protein per 100 g.", "html", None
    )

    assert short == f"{url}#:~:text=Sattu%20has%2020%20g%20of%20protein."
    # Long quotes: the first and last four words. Commas and dashes are encoded: they'd split
    # the fragment.
    assert long == (f"{url}#:~:text=Roasted%20gram%2C%20a%20low%2Dcost,protein%20per%20100%20g.")


def test_a_pdfs_link_opens_it_at_the_page() -> None:
    assert (
        brief.link("https://nin.test/dgi.pdf", "x", "pdf", 12) == "https://nin.test/dgi.pdf#page=12"
    )
    assert brief.link("https://a.test/t.txt", "x", "text", None) == "https://a.test/t.txt"


def test_pdf_page() -> None:
    starts = [0, 100, 250]
    assert [brief.pdf_page(starts, o) for o in (0, 99, 100, 249, 900)] == [1, 1, 2, 2, 3]
    assert brief.pdf_page([], 5) is None


TEXT = "Sattu is roasted gram flour. It has 20 g of protein per 100 g.\nIt keeps for months."


def _brief(quote: str = "It has 20 g of protein per 100 g.", source: str = "s1") -> Brief:
    start = TEXT.index("It has")
    fact = Fact(
        id="f1",
        source=source,
        page_id=7,
        start=start,
        end=start + len("It has 20 g of protein per 100 g."),
        quote=quote,
        link="https://nin.test/a",
        point="20 g of protein per 100 g",
    )
    src = Source(
        id="s1",
        page_id=7,
        url="https://nin.test/a",
        title="Sattu",
        site="nin.test",
        source="institute",
        tier=1,
        published=None,
        format="html",
        sha256=web.digest(TEXT),
        facts=["f1"],
    )
    return Brief(
        topic="Sattu",
        language="en",
        audience="home cooks",
        target_words=1500,
        main_keyword="sattu",
        subject=["sattu"],
        keywords=[],
        questions=[],
        competitors=[],
        gaps=brief.Gaps(),
        sources=[src],
        facts=[fact],
        angle="",
        notes=[],
        usage=Usage(searches=1, pages_read=1, pages_failed=0, pages_skipped=0),
    )


def test_verify_passes_quotes_that_are_the_pages_text() -> None:
    assert brief.verify(_brief(), {7: TEXT}) == []


def test_verify_catches_a_quote_that_isnt() -> None:
    edited = _brief(quote="It has 30 g of protein per 100 g.")  # a number changed by hand
    assert brief.verify(edited, {7: TEXT}) == ["f1: the quote isn't the page's text at 29-62"]


def test_verify_catches_a_page_whose_text_changed_or_is_gone() -> None:
    changed = TEXT.replace("months", "years")
    assert brief.verify(_brief(), {7: changed}) == ["s1: page 7's text changed since the brief"]
    assert brief.verify(_brief(), {}) == ["s1: page 7 has no saved text"]


def test_verify_catches_a_fact_citing_another_source() -> None:
    assert brief.verify(_brief(source="s9"), {7: TEXT}) == ["f1: cites s9, which isn't page 7"]
