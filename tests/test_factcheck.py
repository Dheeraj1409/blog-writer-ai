"""The fact-checker: the lines a part is checked against (its facts, then the brief's best matches
for its uncited sentences), the call (blind: no citations, lines e1, e2, ...), the audit of the
checker's verdicts (no line, a number the lines lack, a health claim called not a fact, no
verdict), the report and its notes, the draft stage through the worker (a step per part, keyed
by the call's digest), the labelled set and its scores, and a person's spot-check."""

import json
import re
from pathlib import Path

import fakes
import psycopg
import pytest
import yaml
from test_writer import _at_draft, _settings, model

from blogwriter import cli, evals, factcheck, gate, jobs, pipeline, worker, writer
from blogwriter.config import Settings
from blogwriter.factcheck import Unit

pytestmark = pytest.mark.anyio
# A worker that runs the draft stage only (`worker --stages draft`): these tests end where the
# post waits for its scorecard.
DRAFTING = {"draft": pipeline.draft}

QUOTES = {f.id: f.quote for f in fakes.brief().facts}


def _written(text: str, planned: list[str] | None = None, key: str = "section-1") -> writer.Written:
    found = factcheck.units(text)
    cited = list(dict.fromkeys(i for u in found for i in u.cited))
    return writer.Written(
        key=key, kind="section", heading="Why sattu", level=2, planned=planned or cited,
        target=100, text=text, words=writer.count(text), cited=cited,
    )  # fmt: skip


# The sentences and the lines


def test_a_parts_sentences_keep_their_citations_and_gaps() -> None:
    found = factcheck.units(
        "Sattu gives 20.6 g of protein per 100 g [f3]. It has [gap: its fibre per 100 g] of"
        " fibre.\n\n- Stir it into water [f4]\n- Add salt"
    )
    assert [(u.n, u.cited, u.gap) for u in found] == [
        (1, ("f3",), False),
        (2, (), True),
        (3, ("f4",), False),
        (4, (), False),
    ]
    assert found[0].text == "Sattu gives 20.6 g of protein per 100 g."


def test_the_lines_are_the_parts_facts_then_matches_for_its_uncited_sentences() -> None:
    part = _written(
        "Sattu gives 20.6 g of protein per 100 g [f3]. Families in Bihar drink it in summer."
        " Roasting lowers the moisture of the flour. Serve it cold.",
        planned=["f3", "f1"],
    )
    found = factcheck.units(part.text)
    # f1 and f3 are the part's; f5 and f6 match its uncited sentences; "Serve it cold" matches
    # nothing. In the brief's order, so the order says nothing about the citations.
    assert factcheck.lines(part, found, fakes.brief()) == ["f1", "f3", "f5", "f6"]


def test_the_lines_stop_at_max_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(factcheck, "MAX_LINES", 3)
    part = _written(
        "Sattu gives 20.6 g of protein per 100 g [f3]. Families in Bihar drink it in summer."
        " Roasting lowers the moisture of the flour.",
        planned=["f3", "f1"],
    )
    shown = factcheck.lines(part, factcheck.units(part.text), fakes.brief())
    assert len(shown) == 3 and {"f1", "f3"} < set(shown)


def test_the_call_is_blind_to_citations_and_leaves_gaps_out() -> None:
    found = factcheck.units(
        "Sattu gives 20.6 g of protein per 100 g [f3]. It has [gap: fibre per 100 g] of fibre."
        " Families in Bihar drink it in summer [f5]."
    )
    sent = factcheck.messages(found, [QUOTES["f3"], QUOTES["f5"]])
    assert sent[0]["content"] == factcheck.FACTCHECK_SYSTEM
    user = sent[1]["content"]
    assert "1: Sattu gives 20.6 g of protein per 100 g." in user
    assert "3: Families in Bihar drink it in summer." in user
    assert "gap" not in user and "fibre" not in user
    assert "f3" not in user and "f5" not in user  # the writer's ids aren't shown
    assert f"e1: {QUOTES['f3']}" in user and "PAGE START" in user
    assert user.endswith("Give a verdict for each sentence: 1, 3.")
    assert factcheck.digest(sent) == factcheck.digest(json.loads(json.dumps(sent)))


def test_a_part_with_no_lines_says_so() -> None:
    sent = factcheck.messages([Unit(1, "Serve it cold.")], [])
    assert "(none: no source line matches this part)" in sent[1]["content"]


# The audit

SHOWN = ["f1", "f3", "f5"]


def _audit(units: list[Unit], answers: list[dict], flagged: dict[int, str] | None = None):
    data = {"sentences": answers}
    return factcheck.audit("section-1", units, SHOWN, QUOTES, data, flagged or {})


def _answer(n: int, verdict: str, lines: list[str] | None = None, missing: str = "") -> dict:
    return {"n": n, "verdict": verdict, "lines": lines or [], "missing": missing}


def test_a_supported_sentence_names_its_line_as_a_fact_id() -> None:
    (c,) = _audit(
        [Unit(1, "Sattu is roasted gram flour.", ("f1",))], [_answer(1, "supported", ["e1"])]
    )
    assert (c.verdict, c.evidence, c.said, c.notes) == ("supported", ["f1"], None, [])
    assert c.fact and not c.failing and not c.miscited and not c.uncited


def test_supported_with_a_number_the_lines_lack_is_partly() -> None:
    (c,) = _audit(
        [Unit(1, "Sattu gives 25 g of protein per 100 g.", ("f3",))],
        [_answer(1, "supported", ["e2"])],
    )
    assert (c.verdict, c.said, c.evidence) == ("partly", "supported", ["f3"])
    assert c.missing == "25: not in the lines" and c.failing


def test_supported_in_english_with_few_of_its_words_in_the_lines_is_not_supported() -> None:
    units = [
        Unit(1, "Sattu strengthens the immune system and gives a sense of well-being."),
        Unit(2, "Families in Bihar drink sattu in the summer months."),  # 4 of 5 words
        Unit(3, "Roasted sattu lowers its moisture and keeps it fresh."),  # roasted ~ roasting
    ]
    answers = [_answer(n, "supported", ["e3"]) for n in (1, 2)] + [_answer(3, "supported", ["e1"])]
    shown = ["f1", "f3", "f5"]
    data = {"sentences": answers}
    checks = factcheck.audit("intro", units, shown, QUOTES, data, {}, subject="sattu")
    assert [(c.verdict, c.said) for c in checks] == [
        ("unsupported", "supported"),
        ("supported", None),
        ("unsupported", "supported"),  # e1 is f1: "Sattu is roasted gram flour."
    ]
    assert checks[0].missing == "strengthen, immune, system, give, sense, well"
    assert checks[0].notes == ["supported by the checker, but only 0 of its 6 words are in f5"]
    # Moisture is f6's: named, 3 of the 5 words are in it, and the sentence passes.
    shown = ["f6"]
    (c,) = factcheck.audit(
        "intro", units[2:], shown, QUOTES, {"sentences": [_answer(3, "supported", ["e1"])]}, {},
        subject="sattu",
    )  # fmt: skip
    assert c.verdict == "supported"
    # Hinglish is left to the checker: its lines are in English.
    (h,) = factcheck.audit(
        "intro", units[:1], ["f5"], QUOTES, {"sentences": [_answer(1, "supported", ["e1"])]}, {},
        language="hinglish", subject="sattu",
    )  # fmt: skip
    assert h.verdict == "supported"


def test_supported_or_partly_with_no_line_is_not_supported() -> None:
    checks = _audit(
        [Unit(1, "Stir it well."), Unit(2, "Sattu is flour.")],
        [_answer(1, "partly", [], "how long"), _answer(2, "supported", ["e9"])],  # e9 not shown
    )
    assert [(c.verdict, c.said) for c in checks] == [
        ("unsupported", "partly"),
        ("unsupported", "supported"),
    ]
    assert checks[0].missing == "how long" and checks[1].missing == "no line named"


def test_a_health_claim_called_not_a_fact_is_not_supported() -> None:
    checks = _audit(
        [Unit(1, "Sattu boosts immunity."), Unit(2, "Serve it cold.")],
        [_answer(1, "not_a_fact"), _answer(2, "not_a_fact")],
        flagged={1: "health"},
    )
    assert [(c.verdict, c.said) for c in checks] == [
        ("unsupported", "not_a_fact"),
        ("not_a_fact", None),
    ]
    assert checks[0].missing == "a health claim no line states" and not checks[1].fact


def test_no_verdict_an_unknown_verdict_or_no_json_is_unchecked() -> None:
    units = [Unit(1, "Sattu is flour."), Unit(2, "It keeps."), Unit(3, "x", gap=True)]
    checks = _audit(units, [_answer(2, "maybe")])
    assert [c.verdict for c in checks] == ["unchecked", "unchecked", "gap"]
    assert all(c.failing for c in checks[:2]) and not checks[2].fact
    none = factcheck.audit("intro", units, SHOWN, QUOTES, None, {})
    assert [c.verdict for c in none] == ["unchecked", "unchecked", "gap"]


def test_miscited_and_uncited_are_code_to_fix() -> None:
    checks = _audit(
        [Unit(1, "Sattu is roasted gram flour.", ("f3",)), Unit(2, "Families drink it.")],
        [_answer(1, "supported", ["e1"]), _answer(2, "supported", ["3"])],  # "3" as e3
    )
    assert checks[0].miscited and checks[0].evidence == ["f1"]
    assert checks[1].uncited and checks[1].evidence == ["f5"]


def test_health_claims_are_read_by_the_claim_rules_without_the_brands_wording() -> None:
    p = fakes.profile()
    found = [Unit(1, "Sattu boosts immunity."), Unit(2, "Acme Sattu is a source of protein.")]
    assert factcheck.health_claims(found, p.claims, [p.name]) == {1: "health"}


# The report


def test_the_report_counts_support_and_says_when_the_checker_is_the_writer() -> None:
    checks = _audit(
        [Unit(1, "Sattu is roasted gram flour."), Unit(2, "Sattu cures colds."), Unit(3, "Hi.")],
        [_answer(1, "supported", ["e1"]), _answer(2, "unsupported"), _answer(3, "not_a_fact")],
    )
    same = factcheck.report(checks, {"section-1": SHOWN}, ["llama3.2"], ["llama3.2"], [])
    assert same.support == 0.5 and len(same.facts) == 2 and len(same.failing) == 1
    assert not same.independent
    assert any("not an independent check" in n for n in same.notes)
    other = factcheck.report(checks, {"section-1": SHOWN}, ["gpt-x"], ["llama3.2"], [])
    assert other.independent and not other.notes
    assert factcheck.report([], {}, [], [], []).support is None


def test_agreement_counts_false_supported_and_false_failures() -> None:
    pairs = [
        ("supported", "supported"),
        ("partly", "supported"),  # false supported
        ("unsupported", "supported"),  # false supported
        ("supported", "unsupported"),  # false failure
        ("unsupported", "not_a_fact"),  # a fact escaping the score
        ("not_a_fact", "supported"),
    ]
    a = factcheck.agreement(pairs)
    assert (a["false_supported"], a["false_failures"]) == (2, 1)
    assert (a["facts_called_not_a_fact"], a["not_a_fact_called_fact"]) == (1, 1)
    assert a["supported_precision"] == 0.25  # 1 of the 4 the checker passed
    assert (a["support_by_label"], a["support_by_checker"]) == (0.4, 0.6)
    assert a["confusion"]["supported"] == {"supported": 1, "unsupported": 1}


# The draft stage


async def test_the_draft_stage_checks_each_part_once_and_a_rerun_asks_nothing(
    conn: psycopg.AsyncConnection,
) -> None:
    post_id = await _at_draft(conn)
    post = await jobs.claim(conn, ["draft"], lease_s=60, max_attempts=3)
    assert post is not None and post.post_id == post_id
    requests: list[dict] = []
    ctx = jobs.StageContext(conn, post, fakes.fake_gateway(requests, reply=model), _settings())
    research = fakes.brief()
    made = await writer.write(ctx)
    written = len(requests)
    first = await factcheck.check(ctx, made, research, fakes.profile())
    asked = requests[written:]
    assert len(asked) == len(made.parts)
    body = asked[0]
    assert body["gateway"]["feature"] == "checker" and body["temperature"] == 0
    assert body["response_format"]["json_schema"]["name"] == "factcheck"
    assert all("[f" not in r["messages"][1]["content"] for r in asked)  # blind
    assert first.writer_models == ["llama3.2:latest"] and not first.independent

    again = await factcheck.check(ctx, made, research, fakes.profile())  # after a crash
    assert again == first and len(requests) == written + len(made.parts)

    # A part written again (Topic 9) is a new call; the others are saved.
    changed = made.parts[1].model_copy(update={"text": "Sattu is roasted gram flour [f1]."})
    redone = made.model_copy(update={"parts": [made.parts[0], changed, *made.parts[2:]]})
    await factcheck.check(ctx, redone, research, fakes.profile())
    assert len(requests) == written + len(made.parts) + 1
    cur = await conn.execute(
        "SELECT key FROM steps WHERE post_id = %s AND key LIKE 'factcheck:%%' ORDER BY key",
        (post_id,),
    )
    keys = [k for (k,) in await cur.fetchall()]
    assert len(keys) == len(made.parts) + 1
    assert all(k.count(":") == 2 and len(k.rsplit(":", 1)[1]) == 12 for k in keys)


async def test_the_worker_saves_the_draft_with_its_fact_check(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    requests: list[dict] = []
    monkeypatch.setattr(
        "blogwriter.gateway.make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=model)
    )
    post_id = await _at_draft(conn)
    await worker.run(settings, DRAFTING, drain=True)
    checked = await pipeline.drafted(conn, post_id)
    fc = checked.fact_check
    assert fc.support == 1.0 and set(fc.lines) == {p.key for p in checked.draft.parts}

    assert await cli._factcheck(conn, post_id, every=False, as_yaml=False) == 0
    out = capsys.readouterr().out
    assert "ok    1. Sattu is roasted gram flour." in out
    assert 'f1 [site1.test, tier 1] "Sattu is roasted gram flour."' in out
    assert "not a fact" not in out.split("\n\n")[1]  # facts only without --all
    assert await cli._factcheck(conn, post_id, every=True, as_yaml=False) == 0
    assert re.search(r"^-\s+\d+\. Stir it into cold water", capsys.readouterr().out, re.M)

    # A person's spot-check: the file, labelled, scored.
    assert await cli._factcheck(conn, post_id, every=False, as_yaml=True) == 0
    exported = yaml.safe_load(capsys.readouterr().out)
    assert exported["post"] == post_id and exported["parts"][0]["lines"][0]["line"] == "e1"
    # In reading order, though Postgres reorders the keys of the saved `lines`.
    assert [p["part"] for p in exported["parts"]] == [p.key for p in checked.draft.parts]
    for part in exported["parts"]:
        for s in part["sentences"]:
            s["human"] = s["checker"]
    exported["parts"][0]["sentences"][0]["human"] = "partly"  # one the person fails
    path = tmp_path / "post.yaml"
    path.write_text(yaml.safe_dump(exported))
    assert cli._eval_spotcheck([path]) == 0
    out = capsys.readouterr().out
    assert "false supported 1 (failing sentences passed)" in out


async def test_an_eval_run_scores_each_drafts_factual_support(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from test_evals import _topics

    topics, path = _topics(tmp_path, 1)
    (q,) = await evals.queue(conn, "r1", topics, _settings(), path=path)
    assert q.post_id is not None
    await _at_draft(conn, q.post_id)
    requests: list[dict] = []
    monkeypatch.setattr(
        "blogwriter.gateway.make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=model)
    )
    await worker.run(settings, DRAFTING, drain=True)

    run = await evals.score_topics(conn, "r1", topics)
    fc = run["items"][0]["draft"]["fact_check"]
    assert fc["support"] == 1.0 and fc["facts"] > 0 and fc["failing"] == 0
    assert fc["independent"] is False and set(fc["verdicts"]) == {"supported", "not_a_fact"}
    pooled = run["summary"]["draft"]["fact_check"]
    assert pooled["support"] == 1.0 and pooled["facts"] == fc["facts"]
    assert run["versions"]["factcheck"] == [factcheck.FACTCHECK_VERSION]


def test_a_spotcheck_label_must_be_a_verdict() -> None:
    files = [{"post": 4, "parts": [{"part": "intro", "sentences": [
        {"n": 1, "checker": "supported", "human": "yes"},
        {"n": 2, "checker": "supported", "human": None},
        {"n": 3, "checker": "partly", "human": "unsupported"},
    ]}]}]  # fmt: skip
    pairs, problems = factcheck.spotcheck_pairs(files)
    assert pairs == [("unsupported", "partly")]
    assert problems == [
        "post 4 intro sentence 1: human is 'yes', not one of supported, partly, unsupported,"
        " not_a_fact"
    ]


# The labelled set


def test_the_committed_set_has_both_languages_and_every_kind_of_label() -> None:
    facts = evals.load_factcheck()
    assert len(facts.items) == 12
    assert sum(i.language == "en" for i in facts.items) == 6
    for item in facts.items:
        labels = {s.label for s in item.sentences}
        assert "supported" in labels and labels & {"partly", "unsupported"}, item.id
    hindi = next(i for i in facts.items if i.id == "hi-hindi-lines")
    assert any("ऀ" <= ch <= "ॿ" for q in hindi.lines.values() for ch in q)


def test_a_cited_id_must_be_a_line() -> None:
    with pytest.raises(ValueError, match="cites f9, not a line"):
        evals.FactItem.model_validate(
            {
                "id": "x", "language": "en", "lines": {"f1": "Sattu is flour."},
                "sentences": [{"text": "Sattu is flour.", "cited": ["f9"], "label": "supported"}],
            }
        )  # fmt: skip


def _labelled(facts: evals.FactSet, verdict: str | None = None) -> dict:
    """Each item's checks as a checker that answers VERDICT for everything (None: the label)."""
    return {
        i.id: [
            factcheck.Check(part=i.id, n=n, sentence=s.text, verdict=verdict or s.label)  # type: ignore[arg-type]
            for n, s in enumerate(i.sentences, 1)
        ]
        for i in facts.items
    }


def test_a_checker_that_passes_everything_is_caught() -> None:
    facts = evals.load_factcheck()
    failing = sum(s.label in ("partly", "unsupported") for i in facts.items for s in i.sentences)
    right = evals.score_factcheck(facts, _labelled(facts))["summary"]
    assert (right["accuracy"], right["false_supported"], right["false_failures"]) == (1.0, 0, 0)
    lenient = evals.score_factcheck(facts, _labelled(facts, "supported"))["summary"]
    assert lenient["false_supported"] == failing
    assert lenient["support_by_checker"] == 1.0 and lenient["support_by_label"] < 0.6


async def test_the_set_runs_through_the_checkers_prompt_and_audit(tmp_path: Path) -> None:
    facts = evals.load_factcheck()

    def everything_supported(body: dict) -> str:
        user = body["messages"][1]["content"]
        assert "cites" not in user and "[f" not in user
        n = len(user.split("Source lines:")[0].strip().splitlines()) - 1
        return json.dumps(
            {
                "sentences": [
                    {"n": i, "verdict": "supported", "lines": ["e1"], "missing": ""}
                    for i in range(1, n + 1)
                ]
            }  # fmt: skip
        )

    requests: list[dict] = []
    client = fakes.fake_gateway(requests, reply=everything_supported)
    run = await evals.run_factcheck(None, client, "pro", "fc-test", facts)
    s = run["summary"]
    assert len(requests) == 12 and requests[0]["gateway"]["cache"] == "off"
    assert run["set"] == "factcheck"
    assert run["versions"] == {"factcheck": [factcheck.FACTCHECK_VERSION]}
    assert gate.stale(run) == [] and len(run["replies"]) == 12
    # The audit fails what it can: numbers the lines lack ("12 hours", "a glycemic index of
    # 28"), health claims. (It also fails right sentences whose numbers are in a line other than
    # e1, which this checker names for everything.)
    assert s["audit_fixed"] >= 4 and s["audit_broke"] >= 1
    assert s["model_only"]["false_supported"] > s["false_supported"] > 0

    # The saved replies, scored again with no calls; refused once the set has changed.
    again = evals.rescore_factcheck(run, facts)
    assert again["summary"] == s and len(requests) == 12
    with pytest.raises(ValueError, match="other factcheck prompt"):
        evals.rescore_factcheck(run | {"versions": {"factcheck": ["0"]}}, facts)
    changed = tmp_path / "factcheck.yaml"
    changed.write_text(evals.FACTCHECK.read_text() + "\n# a label changed\n")
    with pytest.raises(ValueError, match="changed since run fc-test"):
        evals.rescore_factcheck(run, facts, changed)
