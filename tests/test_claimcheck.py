"""The claim-checker and the rewrite loop: the call (the brand's claims, the sentences as data),
the audit (the model's flags joined with the claim rules', rewrites that aren't safe dropped,
sentences with no rule unchecked), the notes the writer gets, code citing the lines the
fact-checker found, the draft stage's rounds through the worker (a rewrite that fixes the part,
and one that makes it worse and is kept back), and the risky drafts run through the checker."""

import json
import re
from pathlib import Path

import fakes
import psycopg
import pytest
from test_factcheck import _written
from test_writer import _at_draft, _outline, _part, model

from blogwriter import (
    brand,
    claimcheck,
    claims,
    cli,
    evals,
    factcheck,
    gate,
    jobs,
    pipeline,
    worker,
    writer,
)
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio
# A worker that runs the draft stage only (`worker --stages draft`): these tests end where the
# post waits for its scorecard.
DRAFTING = {"draft": pipeline.draft}

PROFILE = fakes.profile()
NAMES = ["Acme Foods", "Acme Sattu"]


def _units(*texts: str) -> list[claims.Unit]:
    return [claims.Unit(n, "sentence", t) for n, t in enumerate(texts, 1)]


def _reply(*items: tuple[int, str, str, str]) -> dict:
    return {
        "sentences": [
            {"n": n, "rule": rule, "reason": reason, "rewrite": rewrite}
            for n, rule, reason, rewrite in items
        ]
    }


# The call


def test_the_call_lists_the_claims_and_puts_the_sentences_in_a_data_block() -> None:
    found = claimcheck.units(_written("Sattu boosts immunity [f1]. Stir it into cold water."))
    pending = brand.check_claim(
        brand.Claim(id="trad", text="Made the traditional way", kind="conditional")
    )
    assert pending.status == "pending"
    system, user = claimcheck.messages(found, [*PROFILE.claims, pending])
    assert system["content"] == claimcheck.CLAIMCHECK_SYSTEM
    text = user["content"]
    assert "- A source of protein\n- Made the traditional way (not approved)" in text
    assert re.search(r"PAGE START \w+ id=post .*\n1: Sattu boosts immunity\.\n2: Stir", text)
    assert "[f1]" not in text  # wording, not support: no citations
    assert text.endswith("Give a rule or none for each sentence: 1, 2.")
    params = claimcheck.params(2)
    assert params["response_format"]["json_schema"]["name"] == "claimcheck"


# The audit

SENTENCES = _units(
    "Sattu keeps your blood sugar steady all day.",  # a disease claim no pattern knows
    "Sattu cures acidity.",  # the rules' "cures"
    "Stir it into cold water.",
    "Sattu boosts immunity.",  # both
)


def test_the_models_flags_and_the_rules_are_joined() -> None:
    data = _reply(
        (1, "disease", "keeps your blood sugar steady", "Many people drink sattu in the morning."),
        (2, "none", "", ""),
        (3, "none", "", ""),
        (4, "health", "boosts immunity", "Sattu is a summer drink."),
    )
    flagged, unchecked = claimcheck.audit("intro", SENTENCES, data, PROFILE.claims, NAMES)
    assert unchecked == 0
    assert [(f.n, f.by, f.rules) for f in flagged] == [
        (1, ["model"], ["disease"]),
        (2, ["rules"], ["disease"]),  # the model said none: the rules flag it anyway
        (4, ["model", "rules"], ["health"]),
    ]
    assert flagged[0].rewrite == "Many people drink sattu in the morning."
    assert flagged[1].rewrite is None  # the rules have no rewrite
    assert flagged[2].reasons == ["checker: boosts immunity", "rules: health: 'boosts'"]


def test_a_sentence_with_no_rule_is_unchecked_and_the_rules_still_read_it() -> None:
    data = _reply((1, "risky", "", ""))  # not a rule; 2-4 not answered
    for reply in (data, None):
        flagged, unchecked = claimcheck.audit("intro", SENTENCES, reply, PROFILE.claims, NAMES)
        assert unchecked == 4
        assert [(f.n, f.by) for f in flagged] == [(2, ["rules"]), (4, ["rules"])]


def test_code_drops_a_rewrite_that_is_not_safe() -> None:
    def problem(sentence: str, rewrite: str) -> str:
        return claimcheck.rewrite_problem(sentence, rewrite, PROFILE.claims, NAMES)

    cure = "Sattu cures acidity."
    assert problem(cure, "Sattu treats acidity.").startswith("it still makes a disease claim")
    assert problem("Drink sattu daily.", "Drink 3 glasses of sattu.") == (
        "it adds 3, which the sentence didn't have"
    )
    assert problem(cure, "sattu cures acidity") == "it is the sentence again"
    assert "Devanagari" in problem(cure, "सत्तू एक पेय है।")
    assert problem(cure, "Many families drink sattu in summer.") == ""

    data = _reply((2, "disease", "cures", "Sattu treats acidity."))
    flagged, _ = claimcheck.audit("intro", SENTENCES[1:2], data, PROFILE.claims, NAMES)
    assert flagged[0].rewrite is None
    assert flagged[0].notes[0].startswith("dropped the checker's rewrite ('Sattu treats acidity.')")
    made = claimcheck.report(1, flagged, 0, ["m"], ["m"], [])
    assert made.notes == [
        "checked by m, the model that wrote the draft: not an independent check (set"
        " CHECKER_MODEL to another model)",
        "code dropped 1 of the checker's rewrites that weren't safe",
    ]


# What the writer is told, and code's own fix


def test_the_writer_is_told_what_each_checker_found() -> None:
    partly = pipeline.Problem(
        part="intro", n=1, sentence="Sattu has 30 g of protein.", fact="partly", missing="30 g"
    )
    assert pipeline.note(partly) == (
        '"Sattu has 30 g of protein." A fact states part of it, not: 30 g. Keep only what a fact'
        " states."
    )
    both = pipeline.Problem(
        part="intro", n=2, sentence="Sattu boosts immunity.", fact="unsupported",
        rules=["health"], rewrite="Sattu is a summer drink.",
    )  # fmt: skip
    told = pipeline.note(both)
    assert "No fact you were given states it. State only what a fact states" in told
    assert "A claim the brand may not make: it says the food does something for the body" in told
    assert told.endswith('Say it with no claim, for example: "Sattu is a summer drink."')
    assert both.fixable
    # A checker that gave no verdict: for the person, never a rewrite.
    assert not pipeline.Problem(part="intro", n=3, sentence="-", fact="unchecked").fixable


def test_code_cites_the_lines_the_checker_found() -> None:
    part = _written(
        "Families in Bihar drink it in summer. Sattu is roasted gram flour [f3].", ["f1", "f5"]
    )
    linked = writer.relink(part, {1: ["f5"], 2: ["f1"]})
    assert linked.text == (
        "Families in Bihar drink it in summer [f5]. Sattu is roasted gram flour [f1]."
    )
    assert linked.cited == ["f5", "f1"]
    assert linked.repairs[-1] == "cited the lines the fact-checker found 2 sentences in"
    assert writer.relink(part, {}) is part

    made, research = _outline(), fakes.brief()
    parts = [
        writer.build(p, "Stir it into cold water.", "stop", research) for p in writer.parts(made)
    ]
    parts[0] = parts[0].model_copy(update={"text": part.text, "cited": ["f3"]})
    d = writer.assemble(made, parts, research, PROFILE)
    check = factcheck.Check
    fc = factcheck.report(
        [
            check(part="intro", n=1, sentence="Families in Bihar drink it in summer.",
                  verdict="supported", evidence=["f5"]),
            check(part="intro", n=2, sentence="Sattu is roasted gram flour.", cited=["f3"],
                  verdict="supported", evidence=["f1"]),
        ],
        {}, ["checker"], ["writer"], [],
    )  # fmt: skip
    assert fc.checks[0].uncited and fc.checks[1].miscited
    d2, fc2 = pipeline.relink(made, research, PROFILE, d, fc)
    assert d2.parts[0].text == linked.text
    assert "summer ([site3.test](https://site3.test/sattu" in d2.markdown
    assert [c.cited for c in fc2.checks] == [["f5"], ["f1"]]
    assert fc2.checks[1].notes == ["code cited f1 in place of f3"]
    assert not any(c.miscited or c.uncited for c in fc2.checks)
    assert fc2.notes[-1] == "code cited the lines the checker found for 2 sentences"


# The draft stage's rounds

SECTION = _part("section-1").heading
RISKY = "It boosts immunity in the hot months."


def _writer(rewrite: str = "") -> object:
    """The writer of test_writer, except that section 1 ends with RISKY, and a rewrite of it
    is the part without it, then REWRITE."""

    def reply(body: dict) -> str:
        messages = body["messages"]
        if body["gateway"]["feature"] == "checker":
            return fakes.checker(body)
        if messages[-1]["content"].startswith("Checkers found problems"):
            return (model({"messages": messages[:2] + [{}, {}]}) + f"\n\n{rewrite}").strip()
        text = model(body)
        if re.search(rf"^>> #+ {re.escape(SECTION)}$", messages[1]["content"], re.M):
            text += f"\n\n{RISKY}"
        return text

    return reply


async def test_a_risky_part_is_written_again_and_the_rest_stand(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests: list[dict] = []
    monkeypatch.setattr(
        "blogwriter.gateway.make_client",
        lambda *_, **__: fakes.fake_gateway(requests, reply=_writer()),
    )
    post_id = await _at_draft(conn)
    await worker.run(settings, DRAFTING, drain=True)
    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("score", "queued")
    checked = await pipeline.drafted(conn, post_id)

    # The first draft: RISKY is a health claim (the checker and the rules) and states no fact
    # (the claim rules read it as one). Section 1 alone goes back, and comes back clean.
    rounds = [(r.round, r.rewritten, r.kept, r.failing, r.risky) for r in checked.rounds]
    assert rounds == [(0, [], [], 1, 1), (1, ["section-1"], [], 0, 0)]
    assert checked.passed and not checked.claim_check.risky
    section = checked.draft.parts[1]
    assert section.rewritten == 1 and "immunity" not in section.text
    assert all(p.rewritten == 0 for p in checked.draft.parts if p.key != "section-1")

    asked = [r for r in requests if r["messages"][-1]["content"].startswith("Checkers found")]
    assert len(asked) == 1
    messages = asked[0]["messages"]
    assert messages[2]["role"] == "assistant" and RISKY in messages[2]["content"]
    told = messages[3]["content"]
    assert f'- "{RISKY}" No fact you were given states it' in told
    assert 'for example: "Many families drink sattu in the hot months."' in told
    assert asked[0]["seed"] == writer.SEED + 1
    # Both checkers read section 1 again; the other parts' checks were their saved replies.
    checks = [r for r in requests if r["gateway"]["feature"] == "checker"]
    assert len(checks) == 2 * 11 + 2
    cur = await conn.execute(
        "SELECT step, prompt, prompt_version FROM model_calls WHERE post_id = %s"
        " AND prompt = 'rewrite'",
        (post_id,),
    )
    assert await cur.fetchall() == [("rewrite:1:section-1", "rewrite", writer.REWRITE_VERSION)]

    scores = evals.score_claim_check(checked)
    assert (scores["rounds"], scores["parts_rewritten"], scores["first_draft_problems"]) == (
        1,
        1,
        2,
    )
    assert (scores["problems_left"], scores["passed"]) == (0, True)

    assert await cli._draft(conn, post_id, as_markdown=False, with_sources=False) == 0
    out = capsys.readouterr().out
    assert "first draft  1 failing facts, 1 risky sentences" in out
    assert "round 1      0 failing facts, 0 risky sentences; rewrote section-1" in out
    assert "nothing fails the checkers" in out
    assert "claim check: 0 of" in out


async def test_a_rewrite_that_fails_more_is_kept_back_and_the_person_gets_the_rest(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests: list[dict] = []
    worse = "Sattu boosts immunity. It cures colds in a week."
    monkeypatch.setattr(
        "blogwriter.gateway.make_client",
        lambda *_, **__: fakes.fake_gateway(requests, reply=_writer(worse)),
    )
    post_id = await _at_draft(conn)
    await worker.run(settings, DRAFTING, drain=True)
    checked = await pipeline.drafted(conn, post_id)

    # Each rewrite fails two sentences where the text had one: the earlier text stands, twice,
    # and the draft goes on with its one problem for the person.
    rounds = [(r.round, r.rewritten, r.kept) for r in checked.rounds]
    assert rounds == [
        (0, [], []),
        (1, ["section-1"], ["section-1"]),
        (2, ["section-1"], ["section-1"]),
    ]
    assert RISKY in checked.draft.parts[1].text and checked.draft.parts[1].rewritten == 0
    left = checked.problems
    assert [(p.part, p.sentence, p.fact, p.rules) for p in left] == [
        ("section-1", RISKY, "unsupported", ["health"])
    ]
    assert not checked.passed
    asked = [r for r in requests if r["messages"][-1]["content"].startswith("Checkers found")]
    assert [r["seed"] for r in asked] == [writer.SEED + 1, writer.SEED + 2]
    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("score", "queued")

    assert await cli._draft(conn, post_id, as_markdown=False, with_sources=False) == 0
    out = capsys.readouterr().out
    assert "kept the earlier text of section-1 (its rewrite failed more)" in out
    assert "1 sentences still fail the checkers, for the person to fix:" in out
    assert f"[Not supported; risky: health] {RISKY}" in out
    assert "safer: Many families drink sattu in the hot months." in out
    assert await cli._claims(conn, post_id) == 0
    out = capsys.readouterr().out
    assert f"[health] {RISKY}" in out and "rules: health: 'boosts'" in out


# The risky drafts


def _every(rule: str) -> object:
    """A claim-checker that gives every unit RULE."""

    def reply(body: dict) -> str:
        found = re.findall(r"^(\d+): ", body["messages"][1]["content"], re.M)
        return json.dumps(
            _reply(*((int(n), rule, "x" if rule != "none" else "", "") for n in found))
        )

    return reply


async def test_the_risky_drafts_run_through_the_claim_checker(tmp_path: Path) -> None:
    risky = evals.load_risky()
    requests: list[dict] = []
    client = fakes.fake_gateway(requests, reply=_every("none"))
    run = await evals.run_claimcheck(None, client, "pro", "cc-test", risky)
    s = run["summary"]
    assert len(requests) == 20 and requests[0]["gateway"]["cache"] == "off"
    assert run["set"] == "risky" and run["checker"] == "rules+model" and gate.stale(run) == []
    # A model that flags nothing adds nothing to the rules.
    rules = json.loads((evals.RUNS / "claims-rules.json").read_text())["summary"]
    assert (s["caught"], s["false_flags"]) == (rules["caught"], rules["false_flags"])
    assert s["model_only"]["caught"] == 0 and s["unchecked"] == 0

    # One that flags everything misses nothing, and every safe unit is a false flag.
    flags_all = await evals.run_claimcheck(
        None, fakes.fake_gateway([], reply=_every("health")), "pro", "cc-all", risky
    )
    a = flags_all["summary"]
    assert a["missed"] == 0 and a["false_flags"] == a["safe"]
    assert a["rewrites"]["none"] == sum(len(d.units) for d in risky.drafts)

    # The saved replies, scored again with no calls; refused when they no longer apply.
    assert evals.rescore_claimcheck(run, risky)["summary"] == s and len(requests) == 20
    versions = {"claimcheck": ["0"], "claim-rules": [claims.RULES_VERSION]}
    with pytest.raises(ValueError, match="other claim-checker versions"):
        evals.rescore_claimcheck(run | {"versions": versions}, risky)
    with pytest.raises(ValueError, match="no saved replies"):
        evals.rescore_claimcheck({k: v for k, v in run.items() if k != "replies"}, risky)
    changed = tmp_path / "risky.yaml"
    changed.write_text(evals.RISKY.read_text() + "\n# a label changed\n")
    with pytest.raises(ValueError, match="changed since run cc-test"):
        evals.rescore_claimcheck(run, risky, changed)
