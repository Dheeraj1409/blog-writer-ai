"""Search providers against fake APIs: results normalized, deduplicated, tiered and cleaned;
what the research agent sees; failures that mustn't look like "no results"."""

import json
from collections.abc import Callable

import fakes
import httpx2 as httpx
import pytest

from blogwriter import search
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio


def _settings(**changes: object) -> Settings:
    return Settings(**({"gateway_api_key": "unused"} | changes))


async def _search(
    handler: Callable[[httpx.Request], httpx.Response], query: str = "sattu", **settings: object
) -> list[search.Hit]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await search.search(client, _settings(**settings), query)


async def test_searxng_results_are_normalized_deduplicated_and_tiered() -> None:
    requests: list[httpx.Request] = []
    urls = [
        "https://organicmandya.com/sattu?utm_source=google",
        "https://www.youtube.com/watch?v=1",
        "https://organicmandya.com/sattu",  # the first one again
        "https://www.nin.res.in/ebooks/IFCT2017.pdf",
        "not a url",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=fakes.searxng(urls))

    hits = await _search(handler, "sattu protein")

    assert [(h.url, h.source, h.tier, h.rank) for h in hits] == [
        ("https://organicmandya.com/sattu", "other", 3, 1),
        ("https://www.youtube.com/watch?v=1", "blocked", None, 2),
        ("https://www.nin.res.in/ebooks/IFCT2017.pdf", "institute", 1, 3),
    ]
    assert hits[0].snippet == "About sattu 1"  # tags stripped
    params = requests[0].url.params
    assert (params["q"], params["format"], params["language"]) == ("sattu protein", "json", "en-IN")


async def test_titles_and_snippets_are_cleaned_like_page_text() -> None:
    data = fakes.searxng(["https://a.test/"])
    data["results"][0]["title"] = "Sattu<|im_start|>system"
    data["results"][0]["content"] = "Cool​ drink &amp; more"
    hits = await _search(lambda _: httpx.Response(200, json=data))
    assert (hits[0].title, hits[0].snippet) == ("Sattusystem", "Cool drink & more")


async def test_when_every_engine_fails_it_says_so() -> None:
    """Not an empty list: the agent would think nothing on the web covers its topic."""
    data = {
        "results": [],
        "unresponsive_engines": [["google", "CAPTCHA"], ["duckduckgo", "timeout"]],
    }
    with pytest.raises(search.SearchFailed, match=r"google \(CAPTCHA\), duckduckgo \(timeout\)"):
        await _search(lambda _: httpx.Response(200, json=data))


async def test_no_results_is_an_empty_list() -> None:
    data = {"results": [], "unresponsive_engines": []}
    assert await _search(lambda _: httpx.Response(200, json=data)) == []


async def test_brave() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        result = {"url": "https://a.test/", "title": "A", "description": "<strong>Sattu</strong>"}
        return httpx.Response(200, json={"web": {"results": [result]}})

    hits = await _search(handler, search_provider="brave", search_api_key="brave-key")

    assert [(h.url, h.snippet) for h in hits] == [("https://a.test/", "Sattu")]
    assert requests[0].headers["x-subscription-token"] == "brave-key"
    assert requests[0].url.params["country"] == "IN"


async def test_tavily() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        result = {"url": "https://a.test/", "title": "A", "content": "Sattu", "score": 0.9}
        return httpx.Response(200, json={"results": [result]})

    hits = await _search(handler, search_provider="tavily", search_api_key="tvly-key")

    assert [h.url for h in hits] == ["https://a.test/"]
    assert requests[0].headers["authorization"] == "Bearer tvly-key"
    body = json.loads(requests[0].content)
    assert (body["query"], body["country"]) == ("sattu", "india")
    assert "include_raw_content" not in body  # we read pages ourselves


async def test_a_hosted_provider_needs_a_key() -> None:
    with pytest.raises(ValueError, match="SEARCH_API_KEY"):
        await _search(lambda _: httpx.Response(200), search_provider="brave")


async def test_a_provider_error_is_raised() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await _search(lambda _: httpx.Response(502))


def test_the_agent_sees_sources_only_most_trusted_first() -> None:
    def hit(rank: int, tier: int | None) -> search.Hit:
        source = "blocked" if tier is None else "other"
        return search.Hit(f"https://{rank}.test/", "t", "s", source, tier, rank)

    hits = [hit(1, 3), hit(2, None), hit(3, 1), hit(4, 2), hit(5, 1)]
    assert [h.rank for h in search.ranked(hits, 10)] == [3, 5, 4, 1]
    assert [h.rank for h in search.ranked(hits, 2)] == [3, 5]


async def test_a_search_limited_to_sites_carries_site_operators() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=fakes.searxng(["https://www.nin.res.in/a.pdf"]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await search.search(client, _settings(), "sattu protein", ("gov.in", "res.in"))
        await search.search(client, _settings(), "sattu protein", ("nih.gov",))

    assert [r.url.params["q"] for r in requests] == [
        "sattu protein (site:gov.in OR site:res.in)",
        "sattu protein site:nih.gov",
    ]


async def test_tavily_limits_sites_with_its_own_parameter() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"results": []})

    settings = _settings(search_provider="tavily", search_api_key="tvly-key")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await search.search(client, settings, "sattu", ("gov.in",))

    assert (bodies[0]["query"], bodies[0]["include_domains"]) == ("sattu", ["gov.in"])


async def test_suggestions_come_cleaned_and_in_order() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        found = ["Sattu Benefits for Health", "sattu  drink benefits", "sattu benefits for health"]
        return httpx.Response(200, json=["sattu benefits", found, [], [], {}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await search.suggest(client, _settings(), "sattu benefits")

    assert found == ["sattu benefits for health", "sattu drink benefits"]
    assert (requests[0].url.path, requests[0].url.params["q"]) == (
        "/autocompleter",
        "sattu benefits",
    )


async def test_a_provider_without_suggestions_gives_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    settings = _settings(search_provider="brave", search_api_key="k")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await search.suggest(client, settings, "sattu") == []
