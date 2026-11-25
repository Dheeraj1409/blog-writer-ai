"""Source tiers by domain, and the one URL each page is known by."""

import pytest

from blogwriter import sources


@pytest.mark.parametrize(
    ("url", "normal"),
    [
        ("HTTPS://WWW.Example.com:443/a?b=1#top", "https://www.example.com/a?b=1"),
        ("http://example.com", "http://example.com/"),
        ("http://example.com:8080/x", "http://example.com:8080/x"),
        ("https://x.test/p?utm_source=a&id=7&fbclid=z&UTM_Medium=b", "https://x.test/p?id=7"),
        ("https://user:pw@x.test/p", "https://x.test/p"),
        ("http://[2001:db8::1]:80/", "http://[2001:db8::1]/"),
    ],
)
def test_normalize(url: str, normal: str) -> None:
    assert sources.normalize(url) == normal


@pytest.mark.parametrize("url", ["", "example.com/page", "javascript:alert(1)", "http:///x"])
def test_normalize_refuses_what_is_not_a_url_with_a_host(url: str) -> None:
    with pytest.raises(ValueError):
        sources.normalize(url)


@pytest.mark.parametrize(
    ("url", "kind", "tier"),
    [
        ("https://www.fssai.gov.in/claims", "government", 1),
        ("https://pubmed.ncbi.nlm.nih.gov/123/", "government", 1),
        ("https://www.who.int/news", "government", 1),
        ("https://www.nin.res.in/ebooks/IFCT2017.pdf", "institute", 1),
        ("https://www.hsph.harvard.edu/nutritionsource/", "institute", 1),  # wins over .edu
        ("https://www.harvard.edu/", "university", 2),
        ("https://www.iitb.ac.in/x", "university", 2),
        ("https://link.springer.com/article/1", "research", 1),
        ("https://www.mayoclinic.org/x", "health", 2),
        ("https://organicmandya.com/blogs/news/sattu", "other", 3),
        ("https://in.pinterest.com/pin/1/", "blocked", None),
        ("https://www.amazon.in/dp/B0", "blocked", None),
        ("https://youtu.be/abc", "blocked", None),
    ],
)
def test_classify(url: str, kind: str, tier: int | None) -> None:
    assert sources.classify(url) == kind
    assert sources.tier(sources.classify(url)) == tier


@pytest.mark.parametrize(
    "url", ["https://notgov.in/", "https://gov.in.example.com/", "https://fakeyoutube.com/"]
)
def test_a_domain_matches_whole_labels_only(url: str) -> None:
    assert sources.classify(url) == "other"
