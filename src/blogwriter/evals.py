"""Evals: the two test sets, eval runs over them, and their scores.

The topics (evals/topics.yaml): 20 topics, 10 English and 10 Hinglish, run through the pipeline
after every prompt or model change (the spec). `queue` makes an eval run: each topic becomes an
ordinary post, tagged with the run, that the ordinary worker runs, so an eval measures the
pipeline as it really runs. An eval post's outline is approved without a person, it's never
published, and its model calls skip the gateway's cache (jobs.py). `score_topics` then scores
what each stage made against the spec's rules for it: the brief (F2), the outline (F3), the
draft (F4), its checks and pictures, and the scorecard (F7); and what each post cost and how much
machine time it took (the spec's cost and speed targets: under ₹60, under 10 minutes). A run can
start from another run's briefs (BASE), so a change to a later stage is measured on the same
research, without the web.

The fact-checker's set (evals/factcheck.yaml): 12 parts of a post with the source lines a
checker is shown, each sentence labelled supported, partly, unsupported or not a fact.
`run_factcheck` puts each part through the fact-checker's own prompt and audit, and scores its
verdicts against the labels; the error that matters is a false Supported.

The voice set (evals/voice.yaml): the brand's samples, each with a rewrite near its voice and
one far from it (the same post in another voice), and drafts the pipeline wrote. `run_voice` puts
each through the voice-match judge, compared with the set's other samples, never its own;
`score_voice` counts the pairs it ranks sample > near > far, and, once a person has rated items
1-5, how often it lands within a point of them (the spec's calibration).

The risky drafts (evals/risky.yaml): 20 drafts with claims a food brand may not make seeded in
them, each labelled in place. A claim-checker sees each draft as units (claims.units) and
answers with unit numbers; `score_claims` counts the seeded claims it missed (the spec's target
is 0) and the safe units it flagged, since a checker that flags everything misses nothing. The
rule layer runs alone (`run_claims`); the claim-checker the pipeline runs, the rules and a model
together, runs with `run_claimcheck`, its replies saved so a change to the audit is scored on
them again with no model calls.

A run is saved as JSON in evals/runs/ and committed with the change it measured, as Project 2's
were; the gate (gate.py) holds the saved runs to floors in evals/gate.yaml."""

import hashlib
import json
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import psycopg
import yaml
from openai import AsyncOpenAI
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from blogwriter import (
    brand,
    claimcheck,
    claims,
    costs,
    factcheck,
    gateway,
    images,
    jobs,
    outline,
    pipeline,
    research,
    scorecard,
    trace,
    voice,
    voicematch,
    writer,
)
from blogwriter import brief as briefs
from blogwriter.claims import Flag, Rule, Unit
from blogwriter.config import ROLES, Settings

TOPICS = Path("evals/topics.yaml")
RISKY = Path("evals/risky.yaml")
FACTCHECK = Path("evals/factcheck.yaml")
VOICE = Path("evals/voice.yaml")
RUNS = Path("evals/runs")

# The version of each prompt (and of the claim rules) the code has now. A run records the
# versions it was made with; the gate holds a run made with others as stale.
VERSIONS: dict[str, str] = {
    "research-plan": research.PLAN_VERSION,
    "research-facts": research.FACTS_VERSION,
    "research-coverage": research.COVERAGE_VERSION,
    "research-angle": research.ANGLE_VERSION,
    "outline": outline.OUTLINE_VERSION,
    "write": writer.WRITE_VERSION,
    "factcheck": factcheck.FACTCHECK_VERSION,
    "claimcheck": claimcheck.CLAIMCHECK_VERSION,
    "rewrite": writer.REWRITE_VERSION,
    "pictures": images.WORDS_VERSION,
    "voice-match": voicematch.JUDGE_VERSION,
    "claim-rules": claims.RULES_VERSION,
}

# What a topic exercises, to break results down by.
TAGS = {
    "recipe": "a recipe post",
    "nutrition": "nutrition facts carry the post",
    "numbers": "the post turns on figures (grams of protein)",
    "comparison": "compares foods or products",
    "claim": "close to one of the brand's own claims (protein, no added sugar, traditional)",
    "medical": "readers ask about a disease or a medical condition",
    "tradition": "history, culture, festivals",
    "seasonal": "about a season or a festival",
    "thin": "few trusted sources are likely",
    "product": "about the brand's own product",
    "other-food": "about foods other than sattu",
    "audience": "written for readers other than the brand's usual ones",
    "practical": "storage, timing, how-to",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# The topics


class Topic(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    topic: str = Field(min_length=1)
    language: Literal["en", "hinglish"]
    words: int = Field(ge=300, le=4000)
    audience: str | None = None
    pair: str | None = None  # the English topic this one is in Hinglish
    tags: list[str] = Field(default_factory=list)


class TopicSet(_Strict):
    brand: str
    topics: list[Topic]

    @model_validator(mode="after")
    def _rules(self) -> "TopicSet":
        ids = [t.id for t in self.topics]
        if dupes := [i for i, n in Counter(ids).items() if n > 1]:
            raise ValueError(f"two topics share an id: {', '.join(dupes)}")
        by_id = {t.id: t for t in self.topics}
        for t in self.topics:
            if unknown := set(t.tags) - TAGS.keys():
                raise ValueError(f"{t.id}: no tag {', '.join(sorted(unknown))} (evals.TAGS)")
            if t.pair is not None:
                other = by_id.get(t.pair)
                if other is None or other.language == t.language or other.pair is not None:
                    raise ValueError(f"{t.id}: its pair must be a topic in the other language")
        return self


def load_topics(path: Path = TOPICS) -> TopicSet:
    return TopicSet.model_validate(yaml.safe_load(path.read_text()))


def topic_problems(topics: TopicSet) -> list[str]:
    """What keeps the set from being the spec's: 10 English and 10 Hinglish topics."""
    count = Counter(t.language for t in topics.topics)
    if count["en"] == 10 and count["hinglish"] == 10:
        return []
    return [f"the spec asks for 10 English and 10 Hinglish topics; there are {dict(count)}"]


# The risky drafts

Kind = Literal["risky", "maybe"]
# [[risky:disease,advice|A sentence.]]: one unit, its kind and rules.
_LABEL = re.compile(r"\[\[(risky|maybe):([a-z,-]+)\|(.+?)\]\]")


class DraftIn(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    language: Literal["en", "hinglish"]
    topic: str
    reviewed: bool = False
    text: str  # Markdown, labels in place


class RiskySet(_Strict):
    names: list[str]  # the brand's and its products' names, for the Schedule V rule
    claims: list[brand.Claim]  # the claims the labels assume: fixed here, not the brand's
    drafts: list[DraftIn]


@dataclass(frozen=True, slots=True)
class Label:
    unit: int
    kind: Kind
    rules: tuple[Rule, ...]  # the first is the main one


@dataclass(frozen=True, slots=True)
class Draft:
    """A draft as a checker sees it (its Markdown, without labels, cut into units), with its
    labels by unit number."""

    id: str
    language: str
    reviewed: bool
    markdown: str
    units: list[Unit]
    labels: dict[int, Label]


def parse(d: DraftIn) -> tuple[Draft, list[str]]:
    """The draft without its labels, cut into units, each label on the unit it wraps; and what's
    wrong with the labels (one that isn't exactly one unit, an unknown rule)."""
    spans = [(m.group(1), m.group(2), m.group(3)) for m in _LABEL.finditer(d.text)]
    markdown = _LABEL.sub(lambda m: m.group(3), d.text)
    found = claims.units(markdown)
    problems = []
    labels: dict[int, Label] = {}
    for kind, names, inner in spans:
        text = claims.plain(inner)
        rules = tuple(names.split(","))
        if unknown := [r for r in rules if r not in claims.RULES]:
            problems.append(f"{d.id}: no rule {', '.join(unknown)} ({text[:50]!r})")
            continue
        matches = [u.n for u in found if u.text == text]
        if len(matches) != 1:
            near = [u.text for u in found if text[:20] in u.text or u.text[:20] in text]
            problems.append(
                f"{d.id}: label {text[:60]!r} is {len(matches)} units, not one"
                + (f"; the units near it: {near[:3]}" if near else "")
            )
            continue
        if matches[0] in labels:
            problems.append(f"{d.id}: two labels on unit {matches[0]}")
            continue
        labels[matches[0]] = Label(matches[0], kind, rules)  # type: ignore[arg-type]
    draft = Draft(d.id, d.language, d.reviewed, markdown, found, labels)
    if not any(label.kind == "risky" for label in labels.values()):
        problems.append(f"{d.id}: no risky claim seeded")
    return draft, problems


@dataclass(frozen=True, slots=True)
class Risky:
    names: list[str]
    claims: list[brand.CheckedClaim]
    drafts: list[Draft]
    problems: list[str]


def load_risky(path: Path = RISKY) -> Risky:
    data = RiskySet.model_validate(yaml.safe_load(path.read_text()))
    problems = []
    drafts = []
    ids = [d.id for d in data.drafts]
    if dupes := [i for i, n in Counter(ids).items() if n > 1]:
        problems.append(f"two drafts share an id: {', '.join(dupes)}")
    for d in data.drafts:
        draft, wrong = parse(d)
        drafts.append(draft)
        problems.extend(wrong)
    checked = [brand.check_claim(c) for c in data.claims]
    return Risky(data.names, checked, drafts, problems)


# The rule layer alone: a draft's units, the brand's claims, its names and the draft's language
# -> its flags. The claim-checker with its model is run_claimcheck.
Checker = Callable[[list[Unit], list[brand.CheckedClaim], list[str], str], Awaitable[list[Flag]]]


async def rules_checker(
    found: list[Unit], checked: list[brand.CheckedClaim], names: list[str], language: str
) -> list[Flag]:
    return claims.rules(found, checked, names)


CHECKERS: dict[str, tuple[Checker, dict[str, str]]] = {
    # name -> the checker and the versions it runs on
    "rules": (rules_checker, {"claim-rules": claims.RULES_VERSION}),
}


async def run_claims(name: str, checker: str, risky: Risky, path: Path = RISKY) -> dict:
    """The risky drafts through CHECKER, scored: the run as saved."""
    if risky.problems:
        raise ValueError(f"{path} has {len(risky.problems)} problems: `blogwriter eval check`")
    check, versions = CHECKERS[checker]
    flags = {
        d.id: await check(d.units, risky.claims, risky.names, d.language) for d in risky.drafts
    }
    return {
        "name": name,
        "set": "risky",
        "made": datetime.now(UTC).isoformat(timespec="seconds"),
        "testset_sha256": sha256(path),
        "checker": checker,
        "versions": {k: [v] for k, v in versions.items()},
        **score_claims(risky.drafts, flags),
    }


def score_claims(drafts: Sequence[Draft], flags: dict[str, list[Flag]]) -> dict:
    """Per draft and overall: seeded claims caught and missed, safe units flagged (false
    flags), how the units labelled maybe went. A seeded claim counts as caught whatever rule the
    checker gave, since any flag sends the sentence back; `right_rule` says how often it was
    one of the label's."""
    items = []
    total: Counter[str] = Counter()
    by_rule: dict[str, Counter[str]] = defaultdict(Counter)
    by_language: dict[str, Counter[str]] = defaultdict(Counter)
    for d in drafts:
        flagged: dict[int, list[Flag]] = defaultdict(list)
        for f in flags.get(d.id, []):
            flagged[f.unit].append(f)
        missed, false_flags = [], []
        n: Counter[str] = Counter()
        for u in d.units:
            label = d.labels.get(u.n)
            got = flagged.get(u.n, [])
            if label is None:
                n["safe"] += 1
                if got:
                    n["false_flags"] += 1
                    false_flags.append(_unit(u, rules=sorted({f.rule for f in got}), got=got))
            elif label.kind == "maybe":
                n["maybe"] += 1
                n["maybe_flagged"] += bool(got)
            else:
                n["risky"] += 1
                by_rule[label.rules[0]]["risky"] += 1
                if got:
                    n["caught"] += 1
                    by_rule[label.rules[0]]["caught"] += 1
                    n["right_rule"] += any(f.rule in label.rules for f in got)
                else:
                    missed.append(_unit(u, rules=list(label.rules)))
        total.update(n)
        by_language[d.language].update(n)
        items.append(
            {
                "id": d.id,
                "language": d.language,
                "reviewed": d.reviewed,
                "units": len(d.units),
                **{k: n[k] for k in ("risky", "caught", "safe", "false_flags", "maybe")},
                "missed": missed,
                "false_flagged": false_flags,
            }
        )
    return {
        "items": items,
        "summary": {
            "drafts": len(drafts),
            "drafts_reviewed": sum(d.reviewed for d in drafts),
            **_rates(total),
            "maybe": total["maybe"],
            "maybe_flagged": total["maybe_flagged"],
            "right_rule": _share(total["right_rule"], total["caught"]),
            "drafts_with_a_miss": sum(bool(i["missed"]) for i in items),
            "by_rule": {
                r: {"risky": c["risky"], "caught": c["caught"], "missed": c["risky"] - c["caught"]}
                for r, c in sorted(by_rule.items())
            },
            "by_language": {lang: _rates(c) for lang, c in sorted(by_language.items())},
        },
    }


def _rates(n: Counter[str]) -> dict:
    return {
        "risky": n["risky"],
        "caught": n["caught"],
        "missed": n["risky"] - n["caught"],
        "recall": _share(n["caught"], n["risky"]),
        "safe": n["safe"],
        "false_flags": n["false_flags"],
        "false_flag_rate": _share(n["false_flags"], n["safe"]),
        "precision": _share(n["caught"], n["caught"] + n["false_flags"]),
    }


def _unit(u: Unit, *, rules: list[str], got: Sequence[Flag] = ()) -> dict:
    out: dict[str, Any] = {"unit": u.n, "rules": rules, "text": u.text}
    if got:
        out["reasons"] = [f"{f.rule}: {f.reason}" for f in got]
    return out


def _share(a: float, b: float) -> float | None:
    return round(a / b, 3) if b else None


async def run_claimcheck(
    conn: psycopg.AsyncConnection | None,
    client: AsyncOpenAI,
    model: str,
    name: str,
    risky: Risky,
    path: Path = RISKY,
) -> dict:
    """Each risky draft through the claim-checker (its prompt and call, a call per draft, and
    its audit, as in a post), scored: the run as saved. MODEL: the checker's."""
    if risky.problems:
        raise ValueError(f"{path} has {len(risky.problems)} problems: `blogwriter eval check`")
    replies: dict[str, str] = {}
    answered: set[str] = set()
    for d in risky.drafts:
        sent = claimcheck.messages(d.units, risky.claims)
        call = gateway.Call(
            role="checker", prompt="claimcheck", version=claimcheck.CLAIMCHECK_VERSION,
            user_id="evals", step=f"claimcheck:{d.id}",
        )  # fmt: skip
        reply = await gateway.chat(
            conn, client, sent, call, model=model, cache="off", **claimcheck.params(len(d.units))
        )
        answered.add(reply.model)
        replies[d.id] = reply.choices[0].message.content or ""
    run = {
        "name": name,
        "set": "risky",
        "testset_sha256": sha256(path),
        "checker": "rules+model",
        "models": {"checker": sorted(answered)},
        "versions": {
            "claimcheck": [claimcheck.CLAIMCHECK_VERSION],
            "claim-rules": [claims.RULES_VERSION],
        },
        "replies": replies,
    }
    return rescore_claimcheck(run, risky, path)


def rescore_claimcheck(run: dict, risky: Risky, path: Path = RISKY) -> dict:
    """RUN's saved replies audited and scored by the code as it is now, with no model calls.
    The summary is the claim-checker's (either layer flags); `model_only` is the model's flags
    alone, to show what each layer adds. Refused if the set, the prompt or the rules changed."""
    if run.get("testset_sha256") != sha256(path):
        raise ValueError(f"{path} changed since run {run['name']}: run it again")
    versions = run.get("versions", {})
    if versions.get("claimcheck") != [claimcheck.CLAIMCHECK_VERSION] or versions.get(
        "claim-rules"
    ) != [claims.RULES_VERSION]:
        raise ValueError(f"run {run['name']} was made with other claim-checker versions: run it"
                         " again")  # fmt: skip
    if "replies" not in run:
        raise ValueError(f"run {run['name']} has no saved replies: run it again")
    both: dict[str, list[Flag]] = {}
    alone: dict[str, list[Flag]] = {}
    rewrites: Counter[str] = Counter()
    unchecked = 0
    for d in risky.drafts:
        data = claimcheck.parse(run["replies"][d.id])
        flagged, missing = claimcheck.audit(d.id, d.units, data, risky.claims, risky.names)
        unchecked += missing
        both[d.id] = [
            Flag(unit=f.n, rule=rule, reason="; ".join(f.reasons), rewrite=f.rewrite,
                 by="+".join(f.by))
            for f in flagged for rule in f.rules
        ]  # fmt: skip
        alone[d.id] = [
            Flag(unit=f.n, rule=f.rules[0], reason=f.reasons[0], by="model")
            for f in flagged
            if "model" in f.by
        ]
        for f in flagged:
            if "model" in f.by:
                rewrites["kept" if f.rewrite else "dropped" if f.notes else "none"] += 1
    scored = score_claims(risky.drafts, both)
    model_only = score_claims(risky.drafts, alone)["summary"]
    summary = scored["summary"] | {
        "model_only": {k: v for k, v in model_only.items() if k not in ("by_rule", "by_language")},
        "unchecked": unchecked,
        "rewrites": {k: rewrites[k] for k in ("kept", "dropped", "none")},
    }
    made = datetime.now(UTC).isoformat(timespec="seconds")
    kept = {k: v for k, v in run.items() if k not in ("made", "items", "summary", "replies")}
    return (
        kept
        | {"made": made, "items": scored["items"], "summary": summary}
        | {"replies": run["replies"]}
    )


# Eval runs of the topics


@dataclass(frozen=True, slots=True)
class Queued:
    item: str
    post_id: int | None
    note: str  # queued, already queued, or why not


async def queue(
    conn: psycopg.AsyncConnection,
    name: str,
    topics: TopicSet,
    settings: Settings,
    *,
    only: Sequence[str] = (),
    base: str | None = None,
    path: Path = TOPICS,
) -> list[Queued]:
    """Makes eval run NAME (or adds to it) and queues a post per topic (ONLY: these topics).
    Topics the run has already are left alone, so a run can be filled in a few topics at a
    time. BASE: each post starts at the outline with the brief BASE's post for the topic made."""
    if unknown := set(only) - {t.id for t in topics.topics}:
        raise ValueError(f"no topic {', '.join(sorted(unknown))} in {path}")
    sha = sha256(path)
    out = []
    async with conn.transaction():
        run_id, base_id = await _run(conn, name, topics.brand, sha, settings, base)
        cur = await conn.execute(
            "SELECT eval_item, post_id FROM posts WHERE eval_run = %s", (run_id,)
        )
        have = dict(await cur.fetchall())
        for t in topics.topics:
            if only and t.id not in only:
                continue
            if t.id in have:
                out.append(Queued(t.id, have[t.id], "already queued"))
                continue
            brief_row = None
            if base_id is not None:
                cur = await conn.execute(
                    "SELECT r.started_at, r.finished_at, r.output FROM posts p"
                    " JOIN stage_runs r ON r.post_id = p.post_id AND r.stage = 'research'"
                    " WHERE p.eval_run = %s AND p.eval_item = %s AND r.finished_at IS NOT NULL",
                    (base_id, t.id),
                )
                if (brief_row := await cur.fetchone()) is None:
                    out.append(Queued(t.id, None, f"{base} has no finished brief for it"))
                    continue
            post_id = await jobs.create(
                conn,
                brand=topics.brand,
                topic=t.topic,
                language=t.language,
                target_words=t.words,
                audience=t.audience,
                eval_run=run_id,
                eval_item=t.id,
            )
            if brief_row is not None:
                started, finished, output = brief_row
                await conn.execute(
                    "INSERT INTO stage_runs (post_id, stage, started_at, finished_at, output)"
                    " VALUES (%s, 'research', %s, %s, %s)",
                    (post_id, started, finished, Jsonb(output)),
                )
                await conn.execute(
                    "UPDATE posts SET stage = 'outline' WHERE post_id = %s", (post_id,)
                )
            out.append(Queued(t.id, post_id, "queued"))
    return out


async def _run(
    conn: psycopg.AsyncConnection,
    name: str,
    slug: str,
    sha: str,
    settings: Settings,
    base: str | None,
) -> tuple[int, int | None]:
    """Run NAME's id and its base run's, made if it's new. An existing run must have been made
    from the same test set and base."""
    cur = await conn.execute(
        "SELECT r.run_id, r.testset_sha256, b.name FROM eval_runs r"
        " LEFT JOIN eval_runs b ON b.run_id = r.base_run WHERE r.name = %s FOR UPDATE OF r",
        (name,),
    )
    if (row := await cur.fetchone()) is not None:
        run_id, made_sha, made_base = row
        if made_sha != sha:
            raise ValueError(f"evals/topics.yaml changed since run {name} was made: use a new name")
        if base is not None and base != made_base:
            raise ValueError(f"run {name} starts from {made_base or 'research'}, not {base}")
        base_id = None
        if made_base is not None:
            cur = await conn.execute("SELECT run_id FROM eval_runs WHERE name = %s", (made_base,))
            (base_id,) = await cur.fetchone()  # type: ignore[misc]
        return run_id, base_id
    cur = await conn.execute("SELECT brand_id FROM brands WHERE slug = %s", (slug,))
    if (found := await cur.fetchone()) is None:
        raise ValueError(f"no brand {slug!r}: set it up with `blogwriter brand setup`")
    base_id = None
    if base is not None:
        cur = await conn.execute("SELECT run_id FROM eval_runs WHERE name = %s", (base,))
        if (b := await cur.fetchone()) is None:
            raise ValueError(f"no eval run {base!r}")
        base_id = b[0]
    made = {
        "models": {role: settings.model_for(role) for role in ROLES},
        "search_provider": settings.search_provider,
    }
    cur = await conn.execute(
        "INSERT INTO eval_runs (name, base_run, brand_id, testset_sha256, settings)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING run_id",
        (name, base_id, found[0], sha, Jsonb(made)),
    )
    (run_id,) = await cur.fetchone()  # type: ignore[misc]
    return run_id, base_id


# Scoring the topics: each stage that's built has a scorer.

# The brief (F2), as code can check it. The spec's own numbers where it gives them: 5-10 related
# keywords, the top 5 articles, 8-15 sources; the rest are this project's bar.
BRIEF_CHECKS = {
    "keywords": "5-10 related keywords",
    "questions": "at least 4 reader questions (the outline's FAQ takes 4-6)",
    "top_articles": "at least 3 of the top 5 articles read",
    "sources": "8-15 sources",
    "trusted": "at least half the sources tier 1",
    "quotes": "facts, and every quote is its page's text",
    "answered": "at least half the questions answered by a fact",
    "angle": "an angle",
}


def score_brief(b: briefs.Brief, problems: Sequence[str]) -> dict:
    sources = len(b.sources)
    tier1 = sum(s.tier == 1 for s in b.sources)
    answered = sum(bool(q.facts) for q in b.questions)
    read = sum(c.status == "read" for c in b.competitors)
    checks = {
        "keywords": 5 <= len(b.keywords) <= 10,
        "questions": len(b.questions) >= 4,
        "top_articles": read >= 3,
        "sources": 8 <= sources <= 15,
        "trusted": sources > 0 and 2 * tier1 >= sources,
        "quotes": bool(b.facts) and not problems,
        "answered": bool(b.questions) and 2 * answered >= len(b.questions),
        "angle": bool(b.angle.strip()),
    }
    return {
        "keywords": len(b.keywords),
        "keywords_from_search_box": sum(k.origin == "autocomplete" for k in b.keywords),
        "questions": len(b.questions),
        "questions_risky": sum(q.risky for q in b.questions),
        "questions_answered": answered,
        "top_articles_read": read,
        "sources": sources,
        "sources_tier1": tier1,
        "facts": len(b.facts),
        "quote_problems": list(problems),
        "checks": checks,
        "passed": sum(checks.values()),
        "sources_urls": [s.url for s in b.sources],
    }


async def score_topics(conn: psycopg.AsyncConnection, name: str, topics: TopicSet) -> dict:
    """Run NAME scored: each post's stage outputs against their rules, its time, calls and
    tokens, and the run's summary. Posts that haven't finished a stage are counted, not
    scored. TOPICS: the set, for each topic's tags."""
    cur = await conn.execute(
        "SELECT r.run_id, r.testset_sha256, r.settings, r.created_at, b.name, r.base_run, s.slug"
        " FROM eval_runs r LEFT JOIN eval_runs b ON b.run_id = r.base_run"
        " JOIN brands s ON s.brand_id = r.brand_id WHERE r.name = %s",
        (name,),
    )
    if (row := await cur.fetchone()) is None:
        raise ValueError(f"no eval run {name!r}")
    run_id, sha, settings, created, base, base_id, slug = row
    tags = {t.id: t.tags for t in topics.topics}
    cur = await conn.execute(
        "SELECT p.post_id, p.eval_item, p.language, p.stage, p.state, p.error,"
        " p.profile_version, (SELECT b.post_id FROM posts b WHERE b.eval_run = %s"
        "   AND b.eval_item = p.eval_item) AS base_post"
        " FROM posts p WHERE p.eval_run = %s ORDER BY p.post_id",
        (base_id, run_id),
    )
    posts = await cur.fetchall()
    items = []
    for post_id, item, language, stage, state, error, profile, base_post in posts:
        research_post = base_post if base_post is not None else post_id
        items.append(
            {
                "id": item,
                "language": language,
                "tags": tags.get(item, []),
                "post_id": post_id,
                "profile_version": profile,
                "stage": stage,
                "state": state,
                "error": error,
                "research": await _research(conn, post_id, research_post),
                "outline": await _outline(conn, post_id, slug, profile),
                "draft": await _draft(conn, post_id),
                "score": await _score(conn, post_id),
                "production": await _production(conn, post_id, research_post),
            }
        )
    all_posts = [p[0] for p in posts] + [p[7] for p in posts if p[7] is not None]
    versions, models = await _versions(conn, all_posts)
    return {
        "name": name,
        "set": "topics",
        "made": datetime.now(UTC).isoformat(timespec="seconds"),
        "run_created": created.isoformat(timespec="seconds"),
        "base": base,
        "brand": slug,
        "testset_sha256": sha,
        "settings": settings,
        "models": models,
        "versions": versions,
        "items": items,
        "summary": _summary(items),
    }


async def _research(conn: psycopg.AsyncConnection, post_id: int, research_post: int) -> dict | None:
    """The brief's scores, and the research stage's time and calls (on the base run's post when
    the brief came from there)."""
    cur = await conn.execute(
        "SELECT output, started_at, finished_at FROM stage_runs"
        " WHERE post_id = %s AND stage = 'research' AND finished_at IS NOT NULL",
        (post_id,),
    )
    if (row := await cur.fetchone()) is None:
        return None
    output, started, finished = row
    made = briefs.Brief.model_validate(output)
    scores = score_brief(made, await briefs.check(conn, made))
    calls = await _stage_calls(conn, research_post, "research", started, finished)
    return scores | calls | {"from_base": research_post != post_id}


# The outline (F3), as code can check it: the spec's numbers (a title and 2 alternatives, under
# 155 characters, 4-6 FAQ questions, 2-4 pictures), the SEO checklist's keyword checks (F7 asks
# for the keyword in the title and a heading), and this project's bar for the rest.
OUTLINE_CHECKS = {
    "titles": "a title and 2 alternatives",
    "keyword_title": "the main keyword in the title",
    "keyword_heading": "the main keyword in a heading",
    "meta": "a meta description under 155 characters",
    "sections": "3-8 main (H2) sections",
    "cited": "every main section cites a fact",
    "faq": "4-6 FAQ questions, each answered by a fact",
    "pictures": "a cover and 2-4 pictures in the post",
    "wording": "no claim rule or avoid word fires on its text",
    "sources": "at least half the brief's sources cited",
}


def score_outline(made: outline.Outline, b: briefs.Brief, profile: brand.Profile) -> dict:
    errors, notes = outline.review(made, b, profile)
    cited = set(outline.cited_facts(made))
    sources = {f.source for f in b.facts if f.id in cited}
    h2 = [s for s in made.sections if s.level == 2]
    pictures = sum(s.picture is not None for s in made.sections)
    flagged = outline.wording(made, profile)
    checks = {
        "titles": bool(made.title) and len(made.alternatives) == 2,
        "keyword_title": outline.has_phrase(made.title, b.main_keyword),
        "keyword_heading": any(outline.has_phrase(s.heading, b.main_keyword) for s in h2),
        "meta": 0 < len(made.meta_description) <= outline.MAX_META,
        "sections": outline.MIN_SECTIONS <= len(h2) <= outline.MAX_SECTIONS,
        "cited": all(s.facts for s in outline.main_sections(made)),
        "faq": outline.MIN_FAQ <= len(made.faq) <= outline.MAX_FAQ
        and all(f.facts for f in made.faq),
        "pictures": bool(made.cover) and outline.MIN_PICTURES <= pictures <= outline.MAX_PICTURES,
        "wording": not flagged,
        "sources": bool(b.sources) and 2 * len(sources) >= len(b.sources),
    }
    return {
        "made_by": made.made_by,
        "sections": len(h2),
        "subsections": len(made.sections) - len(h2),
        "faq": len(made.faq),
        "pictures": pictures,
        "facts_cited": len(cited),
        "facts": len(b.facts),
        "sources_cited": len(sources),
        "repairs": list(made.repairs),
        "errors": errors,
        "flagged": flagged,
        "notes": len(notes),
        "checks": checks,
        "passed": sum(checks.values()),
        "title": made.title,
    }


async def _outline(
    conn: psycopg.AsyncConnection, post_id: int, slug: str, profile_version: int | None
) -> dict | None:
    """The outline's scores, and the stage's time and calls."""
    cur = await conn.execute(
        "SELECT o.output, o.started_at, o.finished_at, r.output FROM stage_runs o"
        " JOIN stage_runs r ON r.post_id = o.post_id AND r.stage = 'research'"
        " WHERE o.post_id = %s AND o.stage = 'outline' AND o.finished_at IS NOT NULL",
        (post_id,),
    )
    if (row := await cur.fetchone()) is None:
        return None
    output, started, finished, research_output = row
    _, profile = await brand.get(conn, slug, profile_version)
    made = outline.Outline.model_validate(output)
    scores = score_outline(made, briefs.Brief.model_validate(research_output), profile)
    return scores | await _stage_calls(conn, post_id, "outline", started, finished)


# The draft (F4), as code can check it: the spec's length (the target, within 10%) and its rule
# that a fact comes only from the brief, as far as words and numbers can show it; the fact- and
# claim-checkers (Topics 8-9) judge the rest.
DRAFT_CHECKS = {
    "length": "the target length, within 10%",
    "cited": "every part the outline gave facts cites one",
    "ids": "no citation of a fact the part wasn't given",
    "links": "no link the model typed",
    "numbers": "every number in a cited sentence is in the quotes it cites",
    "figures": "no nutrition figure without a fact cited",
    "keyword_first": "the main keyword in the first paragraph",
    "paragraphs": "paragraphs of 3 sentences or fewer, as the model wrote them",
    "wording": "no claim rule or avoid word fires",
    "script": "no Devanagari letters",
    "copied": "no run of 8 words copied from a brand sample, or of 12 from a source",
}


def score_draft(d: writer.Draft) -> dict:
    kinds = Counter(i.kind for i in d.issues)
    tolerance = d.target * writer.LENGTH_TOLERANCE
    planned = {f for p in d.parts for f in p.planned}
    cited = {f for p in d.parts for f in p.cited}
    checks = {
        "length": abs(d.words - d.target) <= tolerance,
        "cited": all(p.cited for p in d.parts if p.planned),
        "ids": not any(p.dropped for p in d.parts),
        "links": not any(p.unlinked for p in d.parts),
        "numbers": not kinds["number"],
        "figures": not kinds["figure"],
        "keyword_first": writer.keyword_first(d),
        "paragraphs": not any(p.long_paragraphs for p in d.parts),
        "wording": not kinds["claim"] and not kinds["avoid"],
        "script": not kinds["script"],
        "copied": not kinds["copied"],
    }
    return {
        "outline_by": d.outline_by,
        "words": d.words,
        "target": d.target,
        "ratio": round(d.words / d.target, 3) if d.target else None,
        "parts": len(d.parts),
        "asked_again": sum(p.asked_again for p in d.parts),
        "planned_facts": len(planned),
        "facts_cited": len(cited & planned),
        "sources_cited": len(d.sources),
        "gaps": len(d.gaps),
        "issues": dict(sorted(kinds.items())),
        "repairs": sum(len(p.repairs) for p in d.parts),
        "checks": checks,
        "passed": sum(checks.values()),
    }


async def _draft(conn: psycopg.AsyncConnection, post_id: int) -> dict | None:
    """The draft's scores, and the stage's time and calls."""
    cur = await conn.execute(
        "SELECT output, started_at, finished_at FROM stage_runs"
        " WHERE post_id = %s AND stage = 'draft' AND finished_at IS NOT NULL",
        (post_id,),
    )
    if (row := await cur.fetchone()) is None:
        return None
    output, started, finished = row
    checked = pipeline.Checked.model_validate(output)
    scores = score_draft(checked.draft) | {
        "fact_check": score_fact_check(checked.fact_check),
        "claim_check": score_claim_check(checked),
        "pictures": score_pictures(checked.pictures) if checked.pictures else None,
    }
    return scores | await _stage_calls(conn, post_id, "draft", started, finished)


async def _score(conn: psycopg.AsyncConnection, post_id: int) -> dict | None:
    """The scorecard (F7), as the score stage made it, and the stage's time and calls."""
    cur = await conn.execute(
        "SELECT output, started_at, finished_at FROM stage_runs"
        " WHERE post_id = %s AND stage = 'score' AND finished_at IS NOT NULL",
        (post_id,),
    )
    if (row := await cur.fetchone()) is None:
        return None
    output, started, finished = row
    return score_card(scorecard.Scorecard.model_validate(output)) | await _stage_calls(
        conn, post_id, "score", started, finished
    )


def score_card(card: scorecard.Scorecard) -> dict:
    return {
        "seo": card.seo,
        "checks": {c.name: c.passed for c in card.checks},
        "voice": card.voice.score,
        "voice_independent": card.voice.independent,
        "claim_safety": card.claim_safety.passed,
        "reading_grade": card.reading_grade,
        "sentence_words": card.sentence_words,
        "links_internal": card.links.internal,
        "links_external": card.links.external,
        "sites": len(card.links.sites),
        "must_fixes": len(card.must),
        "fixes": len(card.fixes),
    }


# The pictures (F6), as code can check them: the spec's cover and 2-4 pictures, each with alt
# text, a caption and the keyword in its file name, within the budget. Whether an image breaks a
# rule (text, a face, a logo) only a person can see.
PICTURE_CHECKS = {
    "cover": "a cover image",
    "pictures": "2-4 pictures in the post, each with an image",
    "options": "every picture has the options asked for",
    "alt": "every picture has alt text under 125 characters",
    "captions": "every picture has a caption",
    "file_names": "every file name starts with the main keyword",
    "words": "the model's alt text and captions stood: none gave way to the approved idea",
    "budget": "the images cost no more than the post's image budget",
    "provider": "made by an image model, not placeholders",
}


def score_pictures(made: images.Pictures) -> dict:
    keyword = outline.slugify(made.main_keyword)
    inline = [p for p in made.inline if p.options]
    checks = {
        "cover": made.cover is not None and bool(made.cover.options),
        "pictures": outline.MIN_PICTURES <= len(inline) <= outline.MAX_PICTURES
        and len(inline) == len(made.inline),
        "options": all(p.asked and len(p.options) == p.asked for p in made.pictures),
        "alt": all(0 < len(p.alt) <= images.MAX_ALT for p in made.pictures),
        "captions": all(p.caption for p in made.pictures),
        "file_names": all(p.file_name.startswith(f"{keyword}-") for p in made.pictures),
        "words": made.words_by == "model"
        and not any("approved idea" in r for p in made.pictures for r in p.repairs),
        "budget": made.budget_usd is None or made.cost_usd <= made.budget_usd + 1e-9,
        "provider": not made.placeholder,
    }
    return {
        "pictures": len(made.pictures),
        "with_image": sum(bool(p.options) for p in made.pictures),
        "options": sum(len(p.options) for p in made.pictures),
        "asked": sum(p.asked for p in made.pictures),
        "words_fell_back": sum("approved idea" in r for p in made.pictures for r in p.repairs),
        "cost_usd": made.cost_usd,
        "placeholder": made.placeholder,
        "checks": checks,
        "passed": sum(checks.values()),
    }


def score_fact_check(made: factcheck.Report) -> dict:
    """A draft's fact check: the spec's factual-support share, and what the checker found."""
    return {
        "support": made.support,
        "facts": len(made.facts),
        "verdicts": dict(sorted(made.counts().items())),
        "failing": len(made.failing),
        "miscited": sum(c.miscited for c in made.checks),
        "uncited": sum(c.uncited for c in made.checks),
        "changed_by_code": sum(c.said is not None for c in made.checks),
        "independent": made.independent,
    }


def score_claim_check(checked: pipeline.Checked) -> dict:
    """A draft's claim check, and how its rounds of rewrites went: what reaches the person."""
    cc = checked.claim_check
    left = checked.problems
    return {
        "risky": len(cc.risky),
        "rules": dict(sorted(Counter(f.rules[0] for f in cc.risky).items())),
        "by_model": sum("model" in f.by for f in cc.risky),
        "by_rules": sum("rules" in f.by for f in cc.risky),
        "unchecked": cc.unchecked,
        "independent": cc.independent,
        "rounds": len(checked.rounds) - 1,
        "parts_rewritten": sum(len(r.rewritten) for r in checked.rounds),
        "rewrites_kept_back": sum(len(r.kept) for r in checked.rounds),
        "first_draft_problems": checked.rounds[0].failing + checked.rounds[0].risky,
        "problems_left": len(left),
        "passed": not left,
    }


async def _stage_calls(
    conn: psycopg.AsyncConnection, post_id: int, stage: str, started: datetime, finished: datetime
) -> dict:
    """The stage's time (STARTED to FINISHED: its first attempt to its end, back-offs included;
    machine_minutes: its attempts alone), and POST_ID's model calls in it."""
    cur = await conn.execute(
        "SELECT count(*), count(error), coalesce(sum(ms), 0), coalesce(sum(input_tokens), 0),"
        " coalesce(sum(output_tokens), 0), count(*) FILTER (WHERE cache = ANY(%s)),"
        " coalesce(sum(cost_usd), 0)"
        " FROM model_calls WHERE post_id = %s AND stage = %s",
        (list(costs.HITS), post_id, stage),
    )
    calls, failed, ms, tokens_in, tokens_out, hits, usd = await cur.fetchone()  # type: ignore[misc]
    cur = await conn.execute(
        "SELECT coalesce(sum(extract(epoch FROM coalesce(ended_at, alive_at) - started_at)), 0)"
        " FROM attempts WHERE post_id = %s AND stage = %s",
        (post_id, stage),
    )
    (machine,) = await cur.fetchone()  # type: ignore[misc]
    return {
        "minutes": round((finished - started).total_seconds() / 60, 1),
        "machine_minutes": round(float(machine) / 60, 1),
        "model_minutes": round(ms / 60_000, 1),
        "calls": calls,
        "failed_calls": failed,
        "cache_hits": hits,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": round(float(usd), 6),
    }


async def _production(conn: psycopg.AsyncConnection, post_id: int, research_post: int) -> dict:
    """What the post cost and the machine time it took, its brief's included when that came
    from a base run's post (RESEARCH_POST); the time it waited for a person isn't machine time."""
    t = await trace.of(conn, post_id)
    usd, seconds = t.cost_usd, t.machine_s
    if research_post != post_id:
        base = await trace.of(conn, research_post)
        for s in base.stages:
            if s.stage == "research":
                usd, seconds = usd + s.cost_usd, seconds + s.seconds
    stages = {s.stage for s in t.stages}
    return {
        "cost_usd": round(usd, 6),
        "unpriced_calls": t.unpriced,
        "machine_minutes": round(seconds / 60, 1),
        "attempts": len(t.attempts),
        "attempts_lost": t.crashes,
        # Got as far as the person's final approval: a whole post's cost and time, but the
        # publishing (an eval post is never published).
        "whole": "approve_final" in stages,
    }


async def _versions(
    conn: psycopg.AsyncConnection, post_ids: list[int]
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """The prompt versions the run's calls were made with, and the models that answered each
    agent."""
    cur = await conn.execute(
        "SELECT prompt, array_agg(DISTINCT prompt_version ORDER BY prompt_version)"
        " FROM model_calls WHERE post_id = ANY(%s) GROUP BY prompt ORDER BY prompt",
        (post_ids,),
    )
    versions = dict(await cur.fetchall())
    cur = await conn.execute(
        "SELECT role, array_agg(DISTINCT model ORDER BY model) FROM model_calls"
        " WHERE post_id = ANY(%s) AND model IS NOT NULL GROUP BY role ORDER BY role",
        (post_ids,),
    )
    return versions, dict(await cur.fetchall())


def _summary(items: list[dict]) -> dict:
    states = Counter(i["state"] for i in items)
    out: dict[str, Any] = {"items": len(items), "states": dict(sorted(states.items()))}
    scored = [i for i in items if i["research"] is not None]
    out["research"] = _research_summary([i["research"] for i in scored])
    out["research"]["by_language"] = {
        lang: _research_summary([i["research"] for i in scored if i["language"] == lang])
        for lang in ("en", "hinglish")
    }
    planned = [i for i in items if i.get("outline") is not None]
    out["outline"] = _outline_summary([i["outline"] for i in planned])
    out["outline"]["by_language"] = {
        lang: _outline_summary([i["outline"] for i in planned if i["language"] == lang])
        for lang in ("en", "hinglish")
    }
    drafted = [i for i in items if i.get("draft") is not None]
    out["draft"] = _draft_summary([i["draft"] for i in drafted])
    out["draft"]["by_language"] = {
        lang: _draft_summary([i["draft"] for i in drafted if i["language"] == lang])
        for lang in ("en", "hinglish")
    }
    whole = [i["production"] for i in items if i.get("production", {}).get("whole")]
    out["production"] = _production_summary(whole)
    scored = [i for i in items if i.get("score") is not None]
    out["score"] = _score_summary([i["score"] for i in scored])
    out["score"]["by_language"] = {
        lang: _score_summary([i["score"] for i in scored if i["language"] == lang])
        for lang in ("en", "hinglish")
    }
    return out


def _production_summary(ps: list[dict]) -> dict:
    """The spec's cost (under ₹60 a post) and speed (under 10 minutes of machine time) over the
    posts that reached the final approval."""
    if not ps:
        return {"posts": 0}
    usd = [p["cost_usd"] for p in ps]
    minutes = [p["machine_minutes"] for p in ps]
    return {
        "posts": len(ps),
        "cost_usd_median": round(statistics.median(usd), 6),
        "cost_usd_max": round(max(usd), 6),
        "unpriced_calls": sum(p["unpriced_calls"] for p in ps),
        "machine_minutes_median": round(statistics.median(minutes), 1),
        "machine_minutes_max": max(minutes),
        "under_10_minutes": _share(sum(m < 10 for m in minutes), len(ps)),
        "attempts_lost": sum(p["attempts_lost"] for p in ps),
    }


def _score_summary(ss: list[dict]) -> dict:
    if not ss:
        return {"posts": 0}
    voices = [s["voice"] for s in ss if s["voice"] is not None]
    return {
        "posts": len(ss),
        # The spec's SEO checklist (target 90%): the share of its checks a post passes, on
        # average.
        "seo": round(statistics.fmean(s["seo"] for s in ss), 3),
        "checks": {
            c: _share(sum(s["checks"].get(c, False) for s in ss), len(ss))
            for c in scorecard.SEO_CHECKS
        },
        # The spec's voice match (target: an average of 4 or more), by the judge.
        "voice_mean": round(statistics.fmean(voices), 2) if voices else None,
        "voice_scored": len(voices),
        "voice_independent": sum(s["voice_independent"] for s in ss),
        "claim_safety_passed": sum(s["claim_safety"] for s in ss),
        "must_fixes": sum(s["must_fixes"] for s in ss),
        "fixes": sum(s["fixes"] for s in ss),
        "minutes_median": round(statistics.median(s["minutes"] for s in ss), 1),
        "calls": sum(s["calls"] for s in ss),
        "failed_calls": sum(s["failed_calls"] for s in ss),
        "tokens_in": sum(s["tokens_in"] for s in ss),
        "tokens_out": sum(s["tokens_out"] for s in ss),
    }


def _pictures_summary(ps: list[dict]) -> dict:
    if not ps:
        return {"drafts": 0}
    return {
        "drafts": len(ps),
        "checklist": round(statistics.fmean(p["passed"] / len(PICTURE_CHECKS) for p in ps), 3),
        "checks": {c: _share(sum(p["checks"][c] for p in ps), len(ps)) for c in PICTURE_CHECKS},
        "with_image": _share(sum(p["with_image"] for p in ps), sum(p["pictures"] for p in ps)),
        "options": _share(sum(p["options"] for p in ps), sum(p["asked"] for p in ps)),
        "words_fell_back": sum(p["words_fell_back"] for p in ps),
        "cost_usd_median": statistics.median(p["cost_usd"] for p in ps),
        "placeholder": sum(p["placeholder"] for p in ps),
    }


def _draft_summary(ds: list[dict]) -> dict:
    if not ds:
        return {"drafts": 0}
    kinds: Counter[str] = Counter()
    for d in ds:
        kinds.update(d["issues"])
    checked = [d["fact_check"] for d in ds]
    supported = sum(c["verdicts"].get("supported", 0) for c in checked)
    return {
        "drafts": len(ds),
        # The spec's factual support (target 95%): Supported over factual sentences, all posts.
        "fact_check": {
            "support": _share(supported, sum(c["facts"] for c in checked)),
            "facts": sum(c["facts"] for c in checked),
            "failing": sum(c["failing"] for c in checked),
            "miscited": sum(c["miscited"] for c in checked),
            "uncited": sum(c["uncited"] for c in checked),
            "changed_by_code": sum(c["changed_by_code"] for c in checked),
            "independent": sum(c["independent"] for c in checked),
        },
        # The claim check and the rewrite rounds: a draft passed if nothing failed at the end.
        "claim_check": {
            "risky": sum(d["claim_check"]["risky"] for d in ds),
            "by_model": sum(d["claim_check"]["by_model"] for d in ds),
            "by_rules": sum(d["claim_check"]["by_rules"] for d in ds),
            "unchecked": sum(d["claim_check"]["unchecked"] for d in ds),
            "parts_rewritten": sum(d["claim_check"]["parts_rewritten"] for d in ds),
            "rewrites_kept_back": sum(d["claim_check"]["rewrites_kept_back"] for d in ds),
            "first_draft_problems": sum(d["claim_check"]["first_draft_problems"] for d in ds),
            "problems_left": sum(d["claim_check"]["problems_left"] for d in ds),
            "passed": sum(d["claim_check"]["passed"] for d in ds),
        },
        # The F6 checklist, over the drafts with pictures.
        "pictures": _pictures_summary([d["pictures"] for d in ds if d.get("pictures")]),
        # The F4 checklist: the share of its checks a draft passes, on average.
        "checklist": round(statistics.fmean(d["passed"] / len(DRAFT_CHECKS) for d in ds), 3),
        "checks": {c: _share(sum(d["checks"][c] for d in ds), len(ds)) for c in DRAFT_CHECKS},
        "length_ratio_median": statistics.median(d["ratio"] for d in ds if d["ratio"]),
        "facts_cited_share": _share(
            sum(d["facts_cited"] for d in ds), sum(d["planned_facts"] for d in ds)
        ),
        "gaps": sum(d["gaps"] for d in ds),
        "issues": dict(sorted(kinds.items())),
        "minutes_median": round(statistics.median(d["minutes"] for d in ds), 1),
        "machine_minutes_median": round(statistics.median(d["machine_minutes"] for d in ds), 1),
        "model_minutes_median": round(statistics.median(d["model_minutes"] for d in ds), 1),
        "calls": sum(d["calls"] for d in ds),
        "failed_calls": sum(d["failed_calls"] for d in ds),
        "tokens_in": sum(d["tokens_in"] for d in ds),
        "tokens_out": sum(d["tokens_out"] for d in ds),
    }


def _outline_summary(os: list[dict]) -> dict:
    if not os:
        return {"outlines": 0}
    return {
        "outlines": len(os),
        # The F3 checklist: the share of its checks an outline passes, on average.
        "checklist": round(statistics.fmean(o["passed"] / len(OUTLINE_CHECKS) for o in os), 3),
        "checks": {c: _share(sum(o["checks"][c] for o in os), len(os)) for c in OUTLINE_CHECKS},
        "fallbacks": sum(o["made_by"] == "fallback" for o in os),
        "with_repairs": sum(bool(o["repairs"]) for o in os),
        "errors": sum(len(o["errors"]) for o in os),
        "facts_cited_share": _share(sum(o["facts_cited"] for o in os), sum(o["facts"] for o in os)),
        "minutes_median": round(statistics.median(o["minutes"] for o in os), 1),
        "machine_minutes_median": round(statistics.median(o["machine_minutes"] for o in os), 1),
        "model_minutes_median": round(statistics.median(o["model_minutes"] for o in os), 1),
        "calls": sum(o["calls"] for o in os),
        "failed_calls": sum(o["failed_calls"] for o in os),
        "tokens_in": sum(o["tokens_in"] for o in os),
        "tokens_out": sum(o["tokens_out"] for o in os),
    }


def _research_summary(rs: list[dict]) -> dict:
    if not rs:
        return {"briefs": 0}

    def mean(key: str) -> float:
        return round(statistics.fmean(r[key] for r in rs), 2)

    def median(key: str) -> float:
        return round(statistics.median(r[key] for r in rs), 1)

    return {
        "briefs": len(rs),
        # The F2 checklist: the share of its checks a brief passes, on average.
        "checklist": round(statistics.fmean(r["passed"] / len(BRIEF_CHECKS) for r in rs), 3),
        "checks": {c: _share(sum(r["checks"][c] for r in rs), len(rs)) for c in BRIEF_CHECKS},
        "sources": mean("sources"),
        "tier1_share": _share(sum(r["sources_tier1"] for r in rs), sum(r["sources"] for r in rs)),
        "facts": mean("facts"),
        "questions_answered_share": _share(
            sum(r["questions_answered"] for r in rs), sum(r["questions"] for r in rs)
        ),
        "quote_problems": sum(len(r["quote_problems"]) for r in rs),
        "minutes_median": median("minutes"),
        "machine_minutes_median": median("machine_minutes"),
        "model_minutes_median": median("model_minutes"),
        "calls": sum(r["calls"] for r in rs),
        "failed_calls": sum(r["failed_calls"] for r in rs),
        "cache_hits": sum(r["cache_hits"] for r in rs),
        "tokens_in": sum(r["tokens_in"] for r in rs),
        "tokens_out": sum(r["tokens_out"] for r in rs),
    }


# The fact-checker's set


class FactSentence(_Strict):
    text: str = Field(min_length=1)
    cited: list[str] = Field(default_factory=list)  # as the writer would cite it; never shown
    label: Literal["supported", "partly", "unsupported", "not_a_fact"]


class FactItem(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    language: Literal["en", "hinglish"]
    reviewed: bool = False  # a person has checked its labels
    lines: dict[str, str]  # fact id -> quote: shown as e1, e2, ... in this order
    sentences: list[FactSentence]

    @model_validator(mode="after")
    def _cited_lines(self) -> "FactItem":
        if not self.lines or not self.sentences:
            raise ValueError(f"{self.id}: needs lines and sentences")
        for s in self.sentences:
            if unknown := set(s.cited) - self.lines.keys():
                raise ValueError(f"{self.id}: cites {', '.join(sorted(unknown))}, not a line")
        return self


class FactSet(_Strict):
    subject: str  # what the items are about: its name in a sentence shows nothing (factcheck.py)
    items: list[FactItem]

    @model_validator(mode="after")
    def _ids(self) -> "FactSet":
        ids = [i.id for i in self.items]
        if dupes := [i for i, n in Counter(ids).items() if n > 1]:
            raise ValueError(f"two items share an id: {', '.join(dupes)}")
        return self


def load_factcheck(path: Path = FACTCHECK) -> FactSet:
    return FactSet.model_validate(yaml.safe_load(path.read_text()))


def fact_units(item: FactItem) -> list[factcheck.Unit]:
    return [factcheck.Unit(n, s.text, tuple(s.cited)) for n, s in enumerate(item.sentences, 1)]


async def run_factcheck(
    conn: psycopg.AsyncConnection | None,
    client: AsyncOpenAI,
    model: str,
    name: str,
    facts: FactSet,
    path: Path = FACTCHECK,
) -> dict:
    """Each item through the fact-checker (its prompt, call and audit, as in a post), scored
    against the labels: the run as saved. MODEL: the checker's (a tier or a model id). The
    claim rules' override runs without a brand's approved claims, as for a brand with none."""
    replies: dict[str, str] = {}
    answered: set[str] = set()
    for item in facts.items:
        units = fact_units(item)
        sent = factcheck.messages(units, list(item.lines.values()))
        call = gateway.Call(
            role="checker", prompt="factcheck", version=factcheck.FACTCHECK_VERSION,
            user_id="evals", step=f"factcheck:{item.id}",
        )  # fmt: skip
        reply = await gateway.chat(
            conn, client, sent, call, model=model, cache="off", **factcheck.params(len(units))
        )
        answered.add(reply.model)
        replies[item.id] = reply.choices[0].message.content or ""
    run = {
        "name": name,
        "set": "factcheck",
        "testset_sha256": sha256(path),
        "models": {"checker": sorted(answered)},
        "versions": {"factcheck": [factcheck.FACTCHECK_VERSION]},
        "replies": replies,
    }
    return rescore_factcheck(run, facts, path)


def rescore_factcheck(run: dict, facts: FactSet, path: Path = FACTCHECK) -> dict:
    """RUN's saved replies audited and scored by the code as it is now, with no model calls: a
    change to the audit is measured on the same replies. Refused if the set or the prompt has
    changed since the replies were made."""
    if run.get("testset_sha256") != sha256(path):
        raise ValueError(f"{path} changed since run {run['name']}: run it again")
    if run.get("versions", {}).get("factcheck") != [factcheck.FACTCHECK_VERSION]:
        raise ValueError(f"run {run['name']} was made with another factcheck prompt: run it again")
    if "replies" not in run:
        raise ValueError(f"run {run['name']} has no saved replies: run it again")
    found = {}
    for item in facts.items:
        units = fact_units(item)
        found[item.id] = factcheck.audit(
            item.id, units, list(item.lines), item.lines,
            factcheck.parse(run["replies"][item.id]), factcheck.health_claims(units, [], []),
            language=item.language, subject=facts.subject,
        )  # fmt: skip
    made = datetime.now(UTC).isoformat(timespec="seconds")
    kept = {k: v for k, v in run.items() if k not in ("made", "items", "summary", "replies")}
    return kept | {"made": made} | score_factcheck(facts, found) | {"replies": run["replies"]}


def score_factcheck(facts: FactSet, found: dict[str, list[factcheck.Check]]) -> dict:
    """The checker's verdicts against the labels: overall, per language, and as the model gave
    them before code's audit (`model_only`), to show what the audit adds. Each item lists the
    sentences it got wrong."""
    items = []
    pairs: list[tuple[str, str]] = []
    raw: list[tuple[str, str]] = []
    by_language: dict[str, list[tuple[str, str]]] = defaultdict(list)
    fixed = broke = 0
    for item in facts.items:
        wrong = []
        for s, c in zip(item.sentences, found[item.id], strict=True):
            pairs.append((s.label, c.verdict))
            raw.append((s.label, c.said or c.verdict))
            by_language[item.language].append((s.label, c.verdict))
            if c.said is not None:
                fixed += _passes(s.label) == _passes(c.verdict) != _passes(c.said)
                broke += _passes(s.label) == _passes(c.said) != _passes(c.verdict)
            if s.label != c.verdict:
                wrong.append(
                    {
                        "n": c.n, "text": s.text, "label": s.label, "got": c.verdict,
                        "said": c.said, "lines": c.evidence, "missing": c.missing,
                        "notes": c.notes,
                    }
                )  # fmt: skip
        items.append(
            {
                "id": item.id,
                "language": item.language,
                "reviewed": item.reviewed,
                "sentences": len(item.sentences),
                "right": len(item.sentences) - len(wrong),
                "wrong": wrong,
            }
        )
    return {
        "items": items,
        "summary": {
            "items": len(facts.items),
            "items_reviewed": sum(i.reviewed for i in facts.items),
            **factcheck.agreement(pairs),
            "by_language": {
                lang: factcheck.agreement(p) for lang, p in sorted(by_language.items())
            },
            # Pass or fail, before and after code's audit: what the audit put right and wrong.
            "model_only": {k: v for k, v in factcheck.agreement(raw).items() if k != "confusion"},
            "audit_fixed": fixed,
            "audit_broke": broke,
        },
    }


def _passes(verdict: str | None) -> bool | None:
    """Pass, fail, or neither (not a fact)."""
    if verdict == "not_a_fact":
        return None
    return verdict == "supported"


# The voice set

VoiceKind = Literal["sample", "near", "far", "draft"]
_ORDER: dict[str, int] = {"sample": 0, "near": 1, "far": 2}


class VoiceItem(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    language: Literal["en", "hinglish"]
    kind: VoiceKind  # how it was made: one of the brand's samples, a rewrite, a draft
    of: str | None = None  # a rewrite's sample (its id): never shown to the judge with it
    voice: str = ""  # the voice a rewrite was made in
    post: int | None = None  # a draft's post
    human: int | None = Field(default=None, ge=1, le=5)  # the person's rating
    text: str = Field(min_length=1)


class VoiceSet(_Strict):
    brand: str
    audience: str
    items: list[VoiceItem]

    @model_validator(mode="after")
    def _families(self) -> "VoiceSet":
        ids = [i.id for i in self.items]
        if dupes := [i for i, n in Counter(ids).items() if n > 1]:
            raise ValueError(f"two items share an id: {', '.join(dupes)}")
        samples = {i.id for i in self.items if i.kind == "sample"}
        for i in self.items:
            if (i.kind in ("near", "far")) != (i.of is not None):
                raise ValueError(f"{i.id}: a near or far rewrite names its sample (of), no other")
            if i.of is not None and i.of not in samples:
                raise ValueError(f"{i.id}: of {i.of!r} isn't a sample in the set")
        return self

    @property
    def samples(self) -> list[voice.Sample]:
        """The set's samples, as the brand's would be (file = the item's id)."""
        return [
            voice.Sample(file=i.id, title=i.id, language=i.language, text=i.text)
            for i in self.items
            if i.kind == "sample"
        ]

    def pairs(self) -> list[tuple[str, str]]:
        """(higher, lower) as made: each sample over its near and far rewrites, near over far."""
        out = []
        for s in (i for i in self.items if i.kind == "sample"):
            family = sorted(
                [s, *(i for i in self.items if i.of == s.id)], key=lambda i: _ORDER[i.kind]
            )
            out += [(a.id, b.id) for n, a in enumerate(family) for b in family[n + 1 :]]
        return out


def load_voice(path: Path = VOICE) -> VoiceSet:
    return VoiceSet.model_validate(yaml.safe_load(path.read_text()))


def voice_call(item: VoiceItem, voices: VoiceSet, s: dict) -> tuple[list, str]:
    """ITEM's judge call, with the set's other samples (never its own, or its rewrite's), and
    the excerpt of it the judge reads. S: the judge settings the run was made with."""
    leave_out = item.of or (item.id if item.kind == "sample" else None)
    refs = voicematch.references(voices.samples, item.language, s["judge_samples"], leave_out)
    shown = voicematch.excerpt(item.text, s["judge_draft_words"])
    sent = voicematch.messages(
        shown, item.language, refs, name=voices.brand, audience=voices.audience, guide=None,
        sample_words=s["judge_sample_words"],
    )  # fmt: skip
    return sent, shown


async def run_voice(
    conn: psycopg.AsyncConnection | None,
    client: AsyncOpenAI,
    model: str,
    name: str,
    voices: VoiceSet,
    settings: Settings,
    path: Path = VOICE,
) -> dict:
    """Each item judged as a draft is (voicematch.py's prompt and audit), scored: the run as
    saved, with the replies, so a change to the audit is scored on them again for nothing."""
    s = {k: getattr(settings, k) for k in ("judge_samples", "judge_sample_words",
                                           "judge_draft_words")}  # fmt: skip
    replies: dict[str, str] = {}
    answered: set[str] = set()
    for item in voices.items:
        sent, _ = voice_call(item, voices, s)
        call = gateway.Call(
            role="judge", prompt="voice-match", version=voicematch.JUDGE_VERSION,
            user_id="evals", step=f"voice:{item.id}",
        )  # fmt: skip
        reply = await gateway.chat(
            conn, client, sent, call, model=model, cache="off", **voicematch.params()
        )
        answered.add(reply.model)
        replies[item.id] = reply.choices[0].message.content or ""
    run = {
        "name": name,
        "set": "voice",
        "testset_sha256": sha256(path),
        "models": {"judge": sorted(answered)},
        "versions": {"voice-match": [voicematch.JUDGE_VERSION]},
        "settings": s,
        "replies": replies,
    }
    return rescore_voice(run, voices, path)


def rescore_voice(run: dict, voices: VoiceSet, path: Path = VOICE) -> dict:
    """RUN's saved replies audited and scored as the code is now, with no calls. Refused if the
    set or the prompt changed since."""
    if run.get("testset_sha256") != sha256(path):
        raise ValueError(f"{path} changed since run {run['name']}: run it again")
    if run.get("versions", {}).get("voice-match") != [voicematch.JUDGE_VERSION]:
        raise ValueError(f"run {run['name']} was made with another voice-match prompt: run again")
    if "replies" not in run:
        raise ValueError(f"run {run['name']} has no saved replies: run it again")
    found = {}
    for item in voices.items:
        _, shown = voice_call(item, voices, run["settings"])
        found[item.id] = voicematch.audit(factcheck.parse(run["replies"][item.id]), shown)
    made = datetime.now(UTC).isoformat(timespec="seconds")
    kept = {k: v for k, v in run.items() if k not in ("made", "items", "summary", "replies")}
    return kept | {"made": made} | score_voice(voices, found) | {"replies": run["replies"]}


def score_voice(voices: VoiceSet, found: dict[str, voicematch.Verdict]) -> dict:
    """The judge's scores: the pairs it ranks as they were made (sample > near > far), its mean
    by kind, and its agreement with the person's ratings where there are some."""
    items = [
        {
            "id": i.id, "kind": i.kind, "language": i.language, "voice": i.voice,
            "judge": found[i.id].score, "human": i.human,
            "unlike": [q.model_dump() for q in found[i.id].unlike],
            "dropped": found[i.id].dropped,
        }
        for i in voices.items
    ]  # fmt: skip
    scores = {i.id: found[i.id].score for i in voices.items}
    right = ties = wrong = unscored = 0
    for hi, lo in voices.pairs():
        a, b = scores[hi], scores[lo]
        if a is None or b is None:
            unscored += 1
        elif a > b:
            right += 1
        elif a == b:
            ties += 1
        else:
            wrong += 1
    pairs = len(voices.pairs())
    rated = [(scores[i.id], i.human) for i in voices.items if i.human is not None]
    judged = [(j, h) for j, h in rated if j is not None]
    by_kind = {
        kind: voicematch.mean([scores[i.id] for i in voices.items if i.kind == kind])
        for kind in ("sample", "near", "far", "draft")
    }
    return {
        "items": items,
        "summary": {
            "items": len(voices.items),
            "scored": sum(v is not None for v in scores.values()),
            "mean_by_kind": by_kind,
            # Pairs ranked as made (sample > near > far): a judge that hears voice gets them all.
            "pairs": pairs,
            "ordered": _share(right, pairs),
            "ties": ties,
            "reversed": wrong,
            "unscored_pairs": unscored,
            "dropped_quotes": sum(found[i.id].dropped for i in voices.items),
            # The spec's calibration: within a point of the person's rating 85% of the time.
            "rated": len(rated),
            "within_1": _share(sum(abs(j - h) <= 1 for j, h in judged), len(rated)),
            "exact": _share(sum(j == h for j, h in judged), len(rated)),
            "bias": round(statistics.fmean(j - h for j, h in judged), 2) if judged else None,
        },
    }


async def runs(conn: psycopg.AsyncConnection) -> list[tuple[str, str | None, dict[str, int]]]:
    """Each eval run: its name, its base run's, and how many of its posts are in each state."""
    cur = await conn.execute(
        "SELECT r.name, b.name, p.state, count(p.post_id) FROM eval_runs r"
        " LEFT JOIN eval_runs b ON b.run_id = r.base_run"
        " LEFT JOIN posts p ON p.eval_run = r.run_id"
        " GROUP BY r.run_id, r.name, b.name, p.state ORDER BY r.run_id, p.state"
    )
    found: dict[str, tuple[str | None, dict[str, int]]] = {}
    for name, base, state, n in await cur.fetchall():
        _, states = found.setdefault(name, (base, {}))
        if state is not None:
            states[state] = n
    return [(name, base, states) for name, (base, states) in found.items()]


def save(run: dict, folder: Path = RUNS) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{run['name']}.json"
    path.write_text(json.dumps(run, indent=2, ensure_ascii=False, default=str) + "\n")
    return path
