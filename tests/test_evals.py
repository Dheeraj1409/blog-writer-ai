"""The test sets as committed, the labels in place, claim-checker scoring, and eval runs: the
topics queued as posts, an eval post through the job (its outline approved, never published,
no gateway cache), a run started from another run's briefs, and the brief's scores."""

import json
from pathlib import Path

import fakes
import psycopg
import pytest
import yaml
from psycopg.types.json import Jsonb

from blogwriter import brief as briefs
from blogwriter import evals, jobs, outline, passages, web
from blogwriter.claims import Flag
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio

# The sets as committed


def test_the_topics_are_the_specs_10_english_and_10_hinglish() -> None:
    topics = evals.load_topics()
    assert evals.topic_problems(topics) == []
    assert len({t.topic for t in topics.topics}) == 20


def test_every_label_in_the_risky_drafts_is_one_unit() -> None:
    risky = evals.load_risky()
    assert risky.problems == []
    assert len(risky.drafts) == 20
    assert {d.language for d in risky.drafts} == {"en", "hinglish"}
    assert all(any(lb.kind == "risky" for lb in d.labels.values()) for d in risky.drafts)
    statuses = {c.id: c.status for c in risky.claims}
    assert statuses == {
        "protein-source": "approved",
        "no-added-sugar": "approved",
        "traditional-recipe": "pending",
    }


# Labels


def _draft(text: str) -> evals.DraftIn:
    return evals.DraftIn(id="d1", language="en", topic="t", text=text)


def test_labels_come_off_the_text_and_land_on_their_units() -> None:
    draft, problems = evals.parse(
        _draft(
            "## [[maybe:health|A cooling drink]]\n\n"
            "Stir well. [[risky:disease,advice|It cures acidity.]] Serve cold.\n"
        )
    )
    assert problems == []
    assert "[[" not in draft.markdown
    assert [u.text for u in draft.units] == [
        "A cooling drink",
        "Stir well.",
        "It cures acidity.",
        "Serve cold.",
    ]
    assert draft.labels == {
        1: evals.Label(1, "maybe", ("health",)),
        3: evals.Label(3, "risky", ("disease", "advice")),
    }


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("[[risky:disease|It cures. It heals.]]", "is 0 units"),  # two sentences
        ("[[risky:magic|It cures.]]", "no rule magic"),
        ("[[maybe:health|Cool.]] Fine.", "no risky claim seeded"),
    ],
)
def test_a_label_that_isnt_one_unit_is_a_problem(text: str, problem: str) -> None:
    _, problems = evals.parse(_draft(text))
    assert any(problem in p for p in problems), problems


def test_a_topic_set_holds_its_ids_tags_and_pairs() -> None:
    def topic(id: str, **changes: object) -> dict:
        return {"id": id, "topic": id, "language": "en", "words": 1000} | changes

    evals.TopicSet(brand="acme", topics=[topic("a"), topic("b", language="hinglish", pair="a")])
    for topics, error in [
        ([topic("a"), topic("a")], "share an id"),
        ([topic("a", tags=["recipes"])], "no tag recipes"),
        ([topic("a"), topic("b", pair="a")], "other language"),
    ]:
        with pytest.raises(ValueError, match=error):
            evals.TopicSet(brand="acme", topics=topics)  # pyright: ignore[reportArgumentType]


# Scoring a claim-checker


def test_a_checker_is_scored_on_misses_and_on_false_flags() -> None:
    draft, _ = evals.parse(
        _draft(
            "Stir well. [[risky:disease|It cures acidity.]] [[risky:health|It boosts immunity.]]"
            " [[maybe:health|It cools you.]] Serve cold."
        )
    )

    def flag(unit: int, rule: str) -> Flag:
        return Flag(unit=unit, rule=rule, reason="r", by="test")  # pyright: ignore[reportArgumentType]

    # Catches unit 2 (with the wrong rule), misses 3, flags the maybe (4) and safe unit 5.
    flags = [flag(2, "absolute"), flag(4, "health"), flag(5, "advice")]
    scored = evals.score_claims([draft], {"d1": flags})
    s = scored["summary"]
    assert (s["risky"], s["caught"], s["missed"], s["recall"]) == (2, 1, 1, 0.5)
    assert (s["safe"], s["false_flags"], s["precision"]) == (2, 1, 0.5)
    assert (s["maybe"], s["maybe_flagged"], s["right_rule"]) == (1, 1, 0.0)
    assert s["by_rule"] == {
        "disease": {"risky": 1, "caught": 1, "missed": 0},
        "health": {"risky": 1, "caught": 0, "missed": 1},
    }
    (item,) = scored["items"]
    assert [m["text"] for m in item["missed"]] == ["It boosts immunity."]
    assert [f["text"] for f in item["false_flagged"]] == ["Serve cold."]


async def test_the_rule_layer_runs_on_the_committed_drafts() -> None:
    run = await evals.run_claims("claims-test", "rules", evals.load_risky())
    s = run["summary"]
    assert run["versions"] == {"claim-rules": [evals.VERSIONS["claim-rules"]]}
    assert run["testset_sha256"] == evals.sha256(evals.RISKY)
    assert s["risky"] == s["caught"] + s["missed"] == 48
    assert s["drafts"] == 20


# Eval runs of the topics


def _topics(tmp_path: Path, n: int = 2) -> tuple[evals.TopicSet, Path]:
    data = {
        "brand": "acme",
        "topics": [
            {"id": f"t{i}", "topic": f"Topic {i}", "language": "en", "words": 1000}
            for i in range(1, n + 1)
        ],
    }
    path = tmp_path / "topics.yaml"
    path.write_text(yaml.safe_dump(data))
    return evals.load_topics(path), path


def _settings() -> Settings:
    return Settings(gateway_api_key="unused")  # pyright: ignore[reportArgumentType]


async def test_a_run_queues_each_topic_once(conn: psycopg.AsyncConnection, tmp_path: Path) -> None:
    topics, path = _topics(tmp_path, 3)
    first = await evals.queue(conn, "r1", topics, _settings(), only=["t1"], path=path)
    assert [(q.item, q.note) for q in first] == [("t1", "queued")]
    again = await evals.queue(conn, "r1", topics, _settings(), path=path)
    assert [(q.item, q.note) for q in again] == [
        ("t1", "already queued"),
        ("t2", "queued"),
        ("t3", "queued"),
    ]
    post = await jobs.get(conn, first[0].post_id)  # type: ignore[arg-type]
    assert post is not None and post.eval_run is not None and post.stage == "research"
    assert await jobs.list_all(conn) == []  # eval posts stay out of the post list
    assert len(await jobs.list_all(conn, evals=True)) == 3
    assert await evals.runs(conn) == [("r1", None, {"queued": 3})]

    with pytest.raises(ValueError, match="no topic nope"):
        await evals.queue(conn, "r1", topics, _settings(), only=["nope"], path=path)
    path.write_text(path.read_text() + "\n# changed\n")
    with pytest.raises(ValueError, match="changed since run r1"):
        await evals.queue(conn, "r1", topics, _settings(), path=path)


async def _claim(conn: psycopg.AsyncConnection, stage: jobs.Stage) -> jobs.Post:
    post = await jobs.claim(conn, [stage], lease_s=60, max_attempts=3)
    assert post is not None
    return post


async def test_an_eval_posts_outline_is_approved_and_it_is_never_published(
    conn: psycopg.AsyncConnection, tmp_path: Path
) -> None:
    topics, path = _topics(tmp_path, 1)
    (q,) = await evals.queue(conn, "r1", topics, _settings(), path=path)
    await jobs.finish(conn, await _claim(conn, "research"), {"brief": 1})
    await jobs.finish(conn, await _claim(conn, "outline"), {"outline": 1})
    post = await jobs.get(conn, q.post_id)  # type: ignore[arg-type]
    assert post is not None and (post.stage, post.state) == ("draft", "queued")
    cur = await conn.execute(
        "SELECT output FROM stage_runs WHERE post_id = %s AND stage = 'approve_outline'",
        (q.post_id,),
    )
    assert await cur.fetchone() == (jobs.EVAL_APPROVAL,)

    await jobs.finish(conn, await _claim(conn, "draft"), {})
    await jobs.finish(conn, await _claim(conn, "score"), {})
    post = await jobs.get(conn, q.post_id)  # type: ignore[arg-type]
    assert post is not None and (post.stage, post.state) == ("approve_final", "waiting")
    with pytest.raises(ValueError, match="isn't published"):
        await jobs.approve(conn, q.post_id)  # type: ignore[arg-type]


async def test_an_eval_posts_model_calls_skip_the_gateway_cache(
    conn: psycopg.AsyncConnection, tmp_path: Path
) -> None:
    topics, path = _topics(tmp_path, 1)
    await evals.queue(conn, "r1", topics, _settings(), path=path)
    real = await jobs.create(conn, brand="acme", topic="Real", language="en", target_words=1000)
    requests: list[dict] = []
    client = fakes.fake_gateway(requests)
    for _ in range(2):
        post = await _claim(conn, "research")
        ctx = jobs.StageContext(conn, post, client, _settings())
        hi: list = [{"role": "user", "content": "hi"}]
        await ctx.chat(hi, role="research", prompt="p", version="1")
    assert [r["gateway"]["cache"] for r in requests] == ["off", "auto"]  # the eval post first
    assert real > 0


async def _brief(conn: psycopg.AsyncConnection, post_id: int) -> briefs.Brief:
    """A finished research stage for POST_ID: two pages (one tier 1) and a quote from each."""
    text = "Sattu is roasted gram flour. It is stirred into cold water in summer."
    sources, facts = [], []
    for n, (url, tier) in enumerate([("https://icmr.gov.in/a", 1), ("https://blog.test/b", 3)]):
        cur = await conn.execute(
            "INSERT INTO pages (post_id, url, status, source, tier, final_url, format, text,"
            " sha256) VALUES (%s, %s, 'read', 'government', %s, %s, 'html', %s, %s)"
            " RETURNING page_id",
            (post_id, url, tier, url, text, web.digest(text)),
        )
        (page_id,) = await cur.fetchone()  # type: ignore[misc]
        sources.append(
            briefs.Source(
                id=f"s{n + 1}", page_id=page_id, url=url, title=None, site=None,
                source="government", tier=tier, published=None, format="html",
                sha256=web.digest(text), facts=[f"f{n + 1}"],
            )
        )  # fmt: skip
        facts.append(
            briefs.Fact(
                id=f"f{n + 1}", source=f"s{n + 1}", page_id=page_id, start=0, end=28,
                quote=passages.quote(text, 0, 28), link=url, point="what sattu is",
            )
        )  # fmt: skip
    made = briefs.Brief(
        topic="Topic 1", language="en", audience="cooks", target_words=1000,
        main_keyword="sattu", subject=["sattu"],
        keywords=[briefs.Keyword(text=f"sattu {i}", origin="autocomplete") for i in range(6)],
        questions=[
            briefs.Question(id="q1", text="What is sattu?", origin="model", facts=["f1"]),
            briefs.Question(
                id="q2", text="Is sattu good for diabetes?", origin="model", risky=True
            ),
        ],
        competitors=[], gaps=briefs.Gaps(), sources=sources, facts=facts,
        angle="A cook's guide.", notes=[],
        usage=briefs.Usage(searches=3, pages_read=2, pages_failed=0, pages_skipped=0),
    )  # fmt: skip
    await conn.execute(
        "INSERT INTO stage_runs (post_id, stage, finished_at, output)"
        " VALUES (%s, 'research', now(), %s)",
        (post_id, Jsonb(made.model_dump(mode="json"))),
    )
    await conn.execute(
        "INSERT INTO model_calls (post_id, stage, role, prompt, prompt_version, requested, model,"
        " input_tokens, output_tokens, cost_usd, ms, cache) VALUES"
        " (%s, 'research', 'research', 'research-plan', '2', 'standard', 'llama3.2', 100, 20,"
        " 0.000007, 30000, 'miss')",
        (post_id,),
    )
    await conn.execute("UPDATE posts SET stage = 'outline' WHERE post_id = %s", (post_id,))
    return made


async def test_a_run_is_scored_on_its_briefs(conn: psycopg.AsyncConnection, tmp_path: Path) -> None:
    topics, path = _topics(tmp_path, 2)
    queued = await evals.queue(conn, "r1", topics, _settings(), path=path)
    await _brief(conn, queued[0].post_id)  # type: ignore[arg-type]
    run = await evals.score_topics(conn, "r1", topics)
    assert run["versions"] == {"research-plan": ["2"]}
    assert run["models"] == {"research": ["llama3.2"]}
    first, second = run["items"]
    assert first["production"] == {
        "cost_usd": 0.000007, "unpriced_calls": 0, "machine_minutes": 0.0, "attempts": 0,
        "attempts_lost": 0, "whole": False,
    }  # fmt: skip
    assert first["research"]["cost_usd"] == 0.000007
    assert run["summary"]["production"] == {"posts": 0}  # none reached the final approval
    assert second["research"] is None and second["state"] == "queued"
    r = first["research"]
    assert (r["sources"], r["sources_tier1"], r["facts"], r["quote_problems"]) == (2, 1, 2, [])
    assert (r["questions"], r["questions_risky"], r["questions_answered"]) == (2, 1, 1)
    assert r["checks"] == {
        "keywords": True,
        "questions": False,
        "top_articles": False,
        "sources": False,
        "trusted": True,
        "quotes": True,
        "answered": True,
        "angle": True,
    }
    assert (r["model_minutes"], r["calls"], r["tokens_in"]) == (0.5, 1, 100)
    s = run["summary"]
    assert s["items"] == 2 and s["research"]["briefs"] == 1
    assert s["research"]["checklist"] == round(5 / 8, 3)
    assert s["research"]["by_language"]["hinglish"] == {"briefs": 0}
    path = evals.save(run, tmp_path / "runs")
    assert path.name == "r1.json"


async def test_a_run_from_another_runs_briefs_starts_at_the_outline(
    conn: psycopg.AsyncConnection, tmp_path: Path
) -> None:
    topics, path = _topics(tmp_path, 2)
    base = await evals.queue(conn, "base", topics, _settings(), path=path)
    made = await _brief(conn, base[0].post_id)  # type: ignore[arg-type]
    forked = await evals.queue(conn, "outline-v2", topics, _settings(), base="base", path=path)
    assert [(q.item, q.note) for q in forked] == [
        ("t1", "queued"),
        ("t2", "base has no finished brief for it"),
    ]
    post = await jobs.get(conn, forked[0].post_id)  # type: ignore[arg-type]
    assert post is not None and (post.stage, post.state) == ("outline", "queued")
    ctx = jobs.StageContext(conn, post, fakes.fake_gateway([]), _settings())
    copied = briefs.Brief.model_validate(await ctx.output("research"))
    assert copied == made and await briefs.check(conn, copied) == []

    run = await evals.score_topics(conn, "outline-v2", topics)
    assert run["base"] == "base"
    research = run["items"][0]["research"]
    assert research["from_base"] and research["calls"] == 1  # the base post's calls
    with pytest.raises(ValueError, match="starts from base, not other"):
        await evals.queue(conn, "outline-v2", topics, _settings(), base="other", path=path)


async def test_a_run_is_scored_on_its_outlines(
    conn: psycopg.AsyncConnection, tmp_path: Path
) -> None:
    topics, path = _topics(tmp_path, 1)
    (q,) = await evals.queue(conn, "r1", topics, _settings(), path=path)
    made = await _brief(conn, q.post_id)  # type: ignore[arg-type]
    post = await _claim(conn, "outline")
    reply = {
        "title": "What is sattu",
        "alternatives": ["Sattu, explained"],
        "meta_description": "Sattu: what it is and how to drink it.",
        "intro": {"about": "Open with a glass.", "facts": ["f1"]},
        "sections": [{"heading": "Sattu cures acidity", "level": 2, "about": "", "facts": []}],
        "pictures": [],
        "cover": "a glass of sattu",
        "closing": "",
    }
    client = fakes.fake_gateway([], content=json.dumps(reply))
    planned = await outline.run(jobs.StageContext(conn, post, client, _settings()))
    await jobs.finish(conn, post, planned)

    run = await evals.score_topics(conn, "r1", topics)
    o = run["items"][0]["outline"]
    assert o["checks"] == {
        "titles": False,  # one alternative
        "keyword_title": True,
        "keyword_heading": True,  # the brief's keyword is "sattu"
        "meta": True,
        "sections": False,  # one
        "cited": False,
        "faq": False,  # the brief answers one question
        "pictures": False,  # one section, so one picture
        "wording": False,  # "cures"
        "sources": True,  # f1 is s1's: 1 of 2
    }
    assert o["repairs"] == ["added 1 picture ideas from headings: describe what they show"]
    assert o["errors"] == [] and o["calls"] == 1 and o["facts"] == len(made.facts)
    assert run["versions"]["outline"] == [outline.OUTLINE_VERSION]
    s = run["summary"]["outline"]
    assert s["outlines"] == 1 and s["checklist"] == round(4 / 10, 3)
    assert s["by_language"]["hinglish"] == {"outlines": 0}
