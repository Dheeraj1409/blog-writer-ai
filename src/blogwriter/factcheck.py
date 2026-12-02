"""The fact-checker (F5a): each sentence of the draft held to the source lines the post may use,
and marked Supported, Partly supported or Not supported, with the lines that support it.

- The lines are the brief's facts: exact quotes, cut from pages the research agent opened and
  checked against them (brief.verify). They're what the writer was given, so they're what a
  sentence may rest on. The checker doesn't search the whole pages again: the wider the
  evidence, the more often a small model finds something that looks like support (a line about
  soy for a sentence about sattu), and a false Supported is the error that reaches readers.
- One call per part of the post: its sentences, numbered, and its lines: the facts the part
  cites or was given, then the facts elsewhere in the brief that best match its uncited
  sentences (BM25), MAX_LINES in all. That fits llama3.2's 4,096 tokens.
- Blind: the sentences go without their citations, and the lines are e1, e2, ... in the brief's
  order, not the writer's ids. A checker shown "[f3]" tends to find that f3 supports it. Code
  then compares what the checker found with what the writer cited: a fact supported by a line
  it doesn't cite (miscited), or cited nowhere (uncited), is code's to fix, without asking the
  writer again (pipeline.relink).
- The model judges; code audits the verdicts. Supported or partly with no line named: Not
  supported. Supported, in English, with fewer than a third of its words in the lines it names:
  Not supported (llama3.2 passed "sattu strengthens the immune system" on lines that never
  mention immunity). Supported with a number the lines don't have: Partly. Not a fact, for a
  sentence the claim rules read as a health or nutrition claim: Not supported, since such a
  claim always needs a source. No verdict for a sentence: unchecked, counted as not supported.
- Each reply is saved as the model gave it, in a step keyed by a digest of the call, and
  audited on every run: a fix to the audit applies to saved replies, and a part whose text
  changed (Topic 9's rewrites) is a new call.
- Independence: the checker should be another model than the writer's (CHECKER_MODEL). The
  report records both, and says so when they're the same: a model grading its own writing
  passes what it believed when it wrote it."""

import asyncio
import hashlib
import json
import re
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import psycopg
from pydantic import BaseModel, ConfigDict, ValidationError

from blogwriter import brand, claims, gateway, jobs, passages, web, writer
from blogwriter import brief as briefs

MAX_LINES = 10  # source lines in a call: ~700 words of quotes, beside a part's sentences
EXTRA_LINES = 4  # of them, facts the part wasn't given that match its uncited sentences
MIN_SHARED = 2  # words a fact must share with a sentence to be shown as a match
TOKENS_PER_SENTENCE = 50  # the reply: a verdict, its lines and what's missing, per sentence
TOKEN_ROOM = 60
# A sentence in English the checker calls supported must have at least this share of its words
# (other than the post's subject) in the lines it names; with fewer, the lines don't state it.
# Words match on their first PREFIX letters: roast, roasted, roasting; diabetes, diabetic.
# Hinglish sentences are left to the checker: their lines are in English or Hindi.
MIN_WORDS_IN_LINES = 1 / 3
PREFIX = 4

# Claim rules that make a sentence a statement of fact about the food, whatever the checker
# calls it: what the food does for the body or a disease, or what nutrients it has.
FACT_RULES: frozenset[claims.Rule] = frozenset({"disease", "disease-risk", "health", "nutrition"})

Verdict = Literal["supported", "partly", "unsupported", "not_a_fact", "gap", "unchecked"]
ASKED: tuple[Verdict, ...] = ("supported", "partly", "unsupported", "not_a_fact")
LABELS: dict[Verdict, str] = {  # the spec's names
    "supported": "Supported",
    "partly": "Partly supported",
    "unsupported": "Not supported",
    "not_a_fact": "Not a fact",
    "gap": "Gap marked by the writer",
    "unchecked": "Not checked",
}
FACTS: frozenset[Verdict] = frozenset({"supported", "partly", "unsupported", "unchecked"})
FAILING: frozenset[Verdict] = frozenset({"partly", "unsupported", "unchecked"})


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Check(_Model):
    """The verdict on one sentence (or list item)."""

    part: str  # the part's key: intro, section-2, faq-1, closing
    n: int  # its number in the part, from 1
    sentence: str  # as a reader reads it: no citation marks
    cited: list[str] = []  # the facts the writer cited in it
    verdict: Verdict
    evidence: list[str] = []  # the facts whose lines support it (supported, partly)
    missing: str = ""  # what no line states (partly, unsupported), in the checker's words
    notes: list[str] = []  # where code changed the checker's verdict, and why
    said: Verdict | None = None  # the checker's own verdict, where code changed it

    @property
    def fact(self) -> bool:
        return self.verdict in FACTS

    @property
    def failing(self) -> bool:
        """Fails the draft: partly or not supported sends its part back to the writer; unchecked
        goes to the person (pipeline.py)."""
        return self.verdict in FAILING

    @property
    def miscited(self) -> bool:
        """Supported by lines, none of them the facts it cites."""
        return (
            self.verdict in ("supported", "partly")
            and bool(self.cited)
            and not set(self.cited) & set(self.evidence)
        )

    @property
    def uncited(self) -> bool:
        """Supported by lines, and cites nothing."""
        return self.verdict in ("supported", "partly") and not self.cited


class Report(_Model):
    version: str  # FACTCHECK_VERSION
    checks: list[Check]  # in reading order
    # Part -> the facts shown as its lines e1, e2, ... (saved as jsonb: the parts' order is lost;
    # `checks` has it.)
    lines: dict[str, list[str]]
    models: list[str]  # the models that answered
    writer_models: list[str]  # the models that wrote the draft
    notes: list[str] = []

    @property
    def facts(self) -> list[Check]:
        return [c for c in self.checks if c.fact]

    @property
    def failing(self) -> list[Check]:
        return [c for c in self.checks if c.failing]

    @property
    def support(self) -> float | None:
        """The spec's metric: the share of factual sentences marked Supported (target 95%)."""
        facts = self.facts
        if not facts:
            return None
        return round(sum(c.verdict == "supported" for c in facts) / len(facts), 3)

    @property
    def independent(self) -> bool:
        return bool(self.models) and not set(self.models) & set(self.writer_models)

    def counts(self) -> dict[str, int]:
        return dict(Counter(c.verdict for c in self.checks))


@dataclass(frozen=True, slots=True)
class Unit:
    """A sentence or list item as the checker sees it."""

    n: int  # from 1, in its part
    text: str  # plain: no citation or gap marks, no Markdown
    cited: tuple[str, ...] = ()
    gap: bool = False  # the writer marked a gap in it: flagged already, nothing to check


def units(text: str) -> list[Unit]:
    """A part's sentences, as writer.review() reads them."""
    return [
        Unit(n, words, tuple(ids), "[gap:" in raw)
        for n, (words, ids, raw) in enumerate(writer.sentences(text), 1)
    ]


# The lines


def lines(part: writer.Written, found: Sequence[Unit], research: briefs.Brief) -> list[str]:
    """The facts PART is checked against (ids), in the brief's order: those it cites or was
    given, then up to EXTRA_LINES others, each the best match (BM25) for one of its uncited
    sentences and sharing MIN_SHARED words with it; MAX_LINES in all."""
    known = {f.id for f in research.facts}
    given = [*part.cited, *part.planned, *(i for u in found for i in u.cited)]
    own = [i for i in dict.fromkeys(given) if i in known][:MAX_LINES]
    others = [f for f in research.facts if f.id not in own]
    bags = [Counter(passages.terms(f.quote)) for f in others]
    matched: dict[str, float] = {}
    for u in found:
        if u.cited or u.gap or not others:
            continue
        wanted = set(passages.terms(u.text))
        scores = passages.bm25(bags, wanted)
        best = max(range(len(others)), key=lambda i: scores[i])
        if scores[best] > 0 and len(wanted & bags[best].keys()) >= MIN_SHARED:
            fact = others[best].id
            matched[fact] = max(matched.get(fact, 0.0), scores[best])
    room = max(0, min(EXTRA_LINES, MAX_LINES - len(own)))
    chosen = set(own) | set(sorted(matched, key=lambda i: -matched[i])[:room])
    return [f.id for f in research.facts if f.id in chosen]


# The prompt

# v1 gave an example of a stronger word ('"all" for "some"'), and llama3.2 answered
# `missing: some` for a sentence in five: a small model copies examples.
FACTCHECK_VERSION = "2"
FACTCHECK_SYSTEM = f"""You check the sentences of a blog post against source lines. Reply with \
JSON only.
{web.DATA_RULE}
The sentences are numbered "1:", "2:", ...; the source lines "e1:", "e2:", ....
For every sentence give its number and a verdict:
- supported: the lines state everything the sentence states as fact, with the same numbers
- partly: a line states its main point, but the sentence adds something no line states: \
another number, a stronger claim, more people, another benefit
- unsupported: no line states its main point, or a line says otherwise
- not_a_fact: advice, a recipe step, an opinion, a question, an invitation to the reader, a \
line that sets the scene, the brand speaking of itself: nothing a source could show to be true \
or false
lines: the lines that state it, e.g. ["e2"], for supported and partly; else [].
missing: for partly and unsupported, the sentence's own words that no line states; else "".
Judge by the lines alone, never by what you know: a true sentence that no line states is \
unsupported. A line in English or Hindi can support a sentence in Hinglish."""

FACTCHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "verdict": {"type": "string", "enum": list(ASKED)},
                    "lines": {"type": "array", "items": {"type": "string"}},
                    "missing": {"type": "string"},
                },
                "required": ["n", "verdict", "lines", "missing"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["sentences"],
    "additionalProperties": False,
}


def messages(found: Sequence[Unit], quotes: Sequence[str]) -> list:
    """The call for a part: its sentences without citations (gaps left out), and QUOTES as
    lines e1, e2, ... in a data block; last, the sentence numbers to answer for."""
    asked = [u for u in found if not u.gap]
    numbered = "\n".join(f"{u.n}: {u.text}" for u in asked)
    if quotes:
        data = "\n".join(f"e{i}: {q}" for i, q in enumerate(quotes, 1))
        source = web.as_data(data, ref="lines", url="(the research brief)", tier=None)
    else:
        source = "(none: no source line matches this part)"
    user = (
        f"Sentences:\n{numbered}\n\nSource lines:\n{source}\n\n"
        f"Give a verdict for each sentence: {', '.join(str(u.n) for u in asked)}."
    )
    return [
        {"role": "system", "content": FACTCHECK_SYSTEM},
        {"role": "user", "content": user},
    ]


def digest(sent: list) -> str:
    """A call's fingerprint, for its step's key: the same sentences, lines and prompt, the same
    saved reply."""
    return hashlib.sha256(json.dumps(sent, sort_keys=True).encode()).hexdigest()[:12]


def health_claims(
    found: Sequence[Unit], approved: Iterable[brand.CheckedClaim], names: Iterable[str]
) -> dict[int, str]:
    """Sentence number -> the claim rule (FACT_RULES) that reads it as a claim about what the
    food does or holds. The brand's approved wording doesn't count, as in claims.rules."""
    asked = [claims.Unit(u.n, "sentence", u.text) for u in found if not u.gap]
    out: dict[int, str] = {}
    for flag in claims.rules(asked, approved, names):
        if flag.rule in FACT_RULES:
            out.setdefault(flag.unit, flag.rule)
    return out


# The audit


class _Reply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    n: int
    verdict: str
    lines: list[str] = []
    missing: str = ""


def parse(reply: str) -> dict | None:
    """The reply's JSON object, or None."""
    try:
        data = json.loads(reply)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def audit(
    part: str,
    found: Sequence[Unit],
    shown: Sequence[str],
    quotes: Mapping[str, str],
    data: dict | None,
    flagged: Mapping[int, str],
    *,
    language: str = "en",
    subject: str = "",
) -> list[Check]:
    """The checker's verdicts on FOUND, held to what code can check. SHOWN: the facts shown as
    e1, e2, ...; QUOTES: fact id -> quote; DATA: the reply's JSON (None: no reply, or not JSON);
    FLAGGED: sentence number -> the claim rule that reads it as a health or nutrition claim;
    LANGUAGE: the post's; SUBJECT: what the post is about ("sattu"), whose name in a sentence
    and a line shows nothing about support."""
    skip = {w[:PREFIX] for w in passages.terms(subject)}
    replies: dict[int, _Reply] = {}
    items = data.get("sentences") if data else None
    for item in items if isinstance(items, list) else []:
        try:
            r = _Reply.model_validate(item)
        except ValidationError:
            continue
        replies.setdefault(r.n, r)
    out = []
    for u in found:
        base = {"part": part, "n": u.n, "sentence": u.text, "cited": list(u.cited)}
        r = replies.get(u.n)
        if u.gap:
            out.append(Check(**base, verdict="gap"))
            continue
        if r is None or r.verdict not in ASKED:
            out.append(Check(**base, verdict="unchecked", notes=["the checker gave no verdict"]))
            continue
        verdict: Verdict = r.verdict  # type: ignore[assignment]  # one of ASKED
        notes: list[str] = []
        evidence = _named(r.lines, shown)
        missing = " ".join(web.clean(r.missing, []).split())[:200]
        if verdict in ("supported", "partly") and not evidence:
            notes.append(f"the checker said {verdict} but named no line it was shown")
            verdict, missing = "unsupported", missing or "no line named"
        if verdict == "supported" and language == "en":
            lost, total = uncovered(u.text, [quotes[e] for e in evidence], skip)
            if total and (total - len(lost)) / total < MIN_WORDS_IN_LINES:
                notes.append(
                    f"supported by the checker, but only {total - len(lost)} of its {total} words"
                    f" are in {', '.join(evidence)}"
                )
                verdict, missing = "unsupported", ", ".join(lost[:6])
        if verdict == "supported":
            have = set().union(*(writer.numbers(quotes[e]) for e in evidence))
            if extra := sorted(writer.numbers(u.text) - have):
                verdict = "partly"
                missing = f"{', '.join(extra)}: not in the lines"
                notes.append(
                    f"supported by the checker, but {', '.join(extra)} isn't in"
                    f" {', '.join(evidence)}"
                )
        if verdict == "not_a_fact" and u.n in flagged:
            verdict = "unsupported"
            missing = missing or f"a {flagged[u.n]} claim no line states"
            notes.append(
                f"the checker called it not a fact; the claim rules read a {flagged[u.n]} claim,"
                " which needs a source"
            )
        if verdict in ("unsupported", "not_a_fact"):
            evidence = []
        if verdict in ("supported", "not_a_fact"):
            missing = ""
        said = r.verdict if verdict != r.verdict else None
        out.append(
            Check(
                **base, verdict=verdict, evidence=evidence, missing=missing, notes=notes,
                said=said,
            )
        )  # fmt: skip
    return out


def uncovered(sentence: str, lines: Iterable[str], skip: set[str]) -> tuple[list[str], int]:
    """SENTENCE's words (passages.terms, beyond SKIP's prefixes) that no line has, matched on
    their first PREFIX letters, and how many words it has."""
    have = {w[:PREFIX] for line in lines for w in passages.terms(line)}
    words = [w for w in dict.fromkeys(passages.terms(sentence)) if w[:PREFIX] not in skip]
    return [w for w in words if w[:PREFIX] not in have], len(words)


def _named(names: Iterable[str], shown: Sequence[str]) -> list[str]:
    """The facts behind the lines the checker named ("e2"; "2", "E2" too), of those shown."""
    out = []
    for name in names:
        m = re.fullmatch(r"\s*[eE]?\s*(\d+)\s*", str(name))
        if m and 1 <= int(m.group(1)) <= len(shown):
            out.append(shown[int(m.group(1)) - 1])
    return list(dict.fromkeys(out))


# The stage's step


async def check(
    ctx: jobs.StageContext,
    draft: writer.Draft,
    research: briefs.Brief,
    profile: brand.Profile,
) -> Report:
    """Every part of DRAFT checked, a step per part, a few at once (checker_calls_at_once)."""
    quotes = {f.id: f.quote for f in research.facts}
    names = [profile.name, *(p.name for p in profile.products)]
    gate = asyncio.Semaphore(ctx.settings.checker_calls_at_once)
    todo = [(p, units(p.text)) for p in draft.parts]
    asking = sum(any(not u.gap for u in found) for _, found in todo)
    done = 0

    async def one(part: writer.Written, found: list[Unit]) -> tuple[list[str], dict | None]:
        nonlocal done
        shown = lines(part, found, research)
        if not any(not u.gap for u in found):
            return shown, None
        sent = messages(found, [quotes[i] for i in shown])
        asked = sum(not u.gap for u in found)
        async with gate:
            reply = await ctx.step(
                f"factcheck:{part.key}:{digest(sent)}", lambda: _ask(ctx, sent, asked)
            )
        done += 1
        await ctx.say(f"checked the facts of {done} of {asking} parts")
        return shown, reply

    replies = await asyncio.gather(*(one(p, found) for p, found in todo))
    checks: list[Check] = []
    shown_by: dict[str, list[str]] = {}
    notes: list[str] = []
    models: set[str] = set()
    for (part, found), (shown, reply) in zip(todo, replies, strict=True):
        shown_by[part.key] = shown
        data = parse(reply["reply"]) if reply else None
        if reply is not None:
            models.add(reply["model"])
            if data is None:
                notes.append(f"{part.key}: the checker's reply wasn't JSON; its sentences are"
                             " unchecked")  # fmt: skip
            elif reply["finish"] == "length":
                notes.append(f"{part.key}: the checker's reply hit its token limit")
        flagged = health_claims(found, profile.claims, names)
        checks += audit(
            part.key, found, shown, quotes, data, flagged,
            language=research.language, subject=research.subject[0] if research.subject else "",
        )  # fmt: skip
    wrote = await answered(ctx.conn, ctx.post.post_id, ("write", "rewrite"))
    return report(checks, shown_by, sorted(models), wrote, notes)


def params(asked: int) -> dict:
    """A call's parameters, for ASKED sentences: room for the reply, held to the schema."""
    return {
        "max_tokens": asked * TOKENS_PER_SENTENCE + TOKEN_ROOM,
        "response_format": gateway.json_schema("factcheck", FACTCHECK_SCHEMA),
    }


async def _ask(ctx: jobs.StageContext, sent: list, asked: int) -> dict:
    reply = await ctx.chat(
        sent, role="checker", prompt="factcheck", version=FACTCHECK_VERSION, **params(asked)
    )
    choice = reply.choices[0]
    return {
        "reply": choice.message.content or "",
        "model": reply.model,
        "finish": choice.finish_reason,
    }


async def answered(
    conn: psycopg.AsyncConnection, post_id: int, prompts: Sequence[str]
) -> list[str]:
    """The models that answered POST_ID's calls with PROMPTS."""
    cur = await conn.execute(
        "SELECT DISTINCT model FROM model_calls WHERE post_id = %s AND prompt = ANY(%s)"
        " AND model IS NOT NULL ORDER BY model",
        (post_id, list(prompts)),
    )
    return [m for (m,) in await cur.fetchall()]


def report(
    checks: list[Check],
    shown: dict[str, list[str]],
    models: list[str],
    writer_models: list[str],
    notes: list[str],
) -> Report:
    made = Report(
        version=FACTCHECK_VERSION,
        checks=checks,
        lines=shown,
        models=models,
        writer_models=writer_models,
    )
    out = list(notes)
    if same := sorted(set(models) & set(writer_models)):
        out.append(
            f"checked by {', '.join(same)}, the model that wrote the draft: not an independent"
            " check (set CHECKER_MODEL to another model)"
        )
    if unchecked := sum(c.verdict == "unchecked" for c in checks):
        out.append(f"{unchecked} sentences got no verdict: counted as not supported")
    if overruled := sum(c.said is not None for c in checks):
        out.append(f"code changed the checker's verdict on {overruled} sentences")
    return made.model_copy(update={"notes": out})


def merge(base: Report, new: Report, order: Sequence[str], changed: Collection[str]) -> Report:
    """The fact check of a draft a person changed some parts of (pipeline._recheck): NEW's
    checks for the CHANGED parts, BASE's for the rest, in ORDER (the parts' keys). BASE's stand
    for a part the person left alone because they're on the same sentences: code may have
    relinked a part after its check (pipeline.relink), so checking it again would ask anew."""
    rank = {key: i for i, key in enumerate(order)}
    kept = [c for c in base.checks if c.part not in changed]
    checks = sorted(
        [*kept, *(c for c in new.checks if c.part in changed)],
        key=lambda c: (rank.get(c.part, len(rank)), c.n),
    )
    lines = {k: v for k, v in base.lines.items() if k not in changed}
    lines |= {k: v for k, v in new.lines.items() if k in changed}

    def part(note: str) -> str:
        return note.split(":", 1)[0]

    notes = [n for n in base.notes if part(n) in rank and part(n) not in changed]
    notes += [n for n in new.notes if part(n) in changed]
    notes += [n for n in base.notes if n.startswith("code cited")]
    models = sorted(set(base.models) | set(new.models))
    return report(checks, lines, models, new.writer_models or base.writer_models, notes)


# A person's spot-check (the spec: the factual-support score is spot-checked by a human on 5
# posts). The report goes out as a file with an empty `human` per sentence; scoring it says
# how far the checker's verdicts can be trusted.

HUMAN = ("supported", "partly", "unsupported", "not_a_fact")


def spotcheck(post_id: int, made: Report, research: briefs.Brief) -> dict:
    """The fact check as a file for a person to label: each part's lines (quote and link) and
    each sentence with the checker's verdict and `human: null`."""
    facts = {f.id: f for f in research.facts}
    parts = []
    # In reading order: the checks' (a list). `lines` is an object, and Postgres's jsonb doesn't
    # keep the order of an object's keys.
    for key in dict.fromkeys(c.part for c in made.checks):
        shown = made.lines.get(key, [])
        checks = [c for c in made.checks if c.part == key and c.verdict != "gap"]
        if not checks:
            continue
        parts.append(
            {
                "part": key,
                "lines": [
                    {"line": f"e{i}", "fact": f, "quote": facts[f].quote, "link": facts[f].link}
                    for i, f in enumerate(shown, 1)
                    if f in facts
                ],
                "sentences": [
                    {
                        "n": c.n,
                        "text": c.sentence,
                        "checker": c.verdict,
                        "lines": [f"e{shown.index(e) + 1}" for e in c.evidence if e in shown],
                        "human": None,
                    }
                    for c in checks
                ],
            }
        )
    return {"post": post_id, "version": made.version, "models": made.models, "parts": parts}


def agreement(pairs: Sequence[tuple[str, str]]) -> dict:
    """How a checker's verdicts compare with labels: PAIRS of (label, verdict), the label one of
    HUMAN. The error that matters most is a false Supported: a sentence the label fails, passed
    to the reader. A false failure costs a rewrite. A fact called not a fact escapes the score."""
    n = len(pairs)
    confusion: dict[str, Counter[str]] = {label: Counter() for label in HUMAN}
    for label, got in pairs:
        confusion[label][got] += 1
    facts = [(label, got) for label, got in pairs if label != "not_a_fact"]
    passed = [label for label, got in pairs if got == "supported"]

    def share(a: int, b: int) -> float | None:
        return round(a / b, 3) if b else None

    return {
        "sentences": n,
        "accuracy": share(sum(label == got for label, got in pairs), n),
        # Pass or fail, on sentences the label calls facts: what sends a draft back.
        "pass_fail_accuracy": share(
            sum((label == "supported") == (got == "supported") for label, got in facts),
            len(facts),
        ),
        "false_supported": sum(
            got == "supported" and label in ("partly", "unsupported") for label, got in pairs
        ),
        "false_failures": sum(label == "supported" and got in FAILING for label, got in pairs),
        "facts_called_not_a_fact": sum(got == "not_a_fact" for _, got in facts),
        "not_a_fact_called_fact": sum(
            label == "not_a_fact" and got != "not_a_fact" for label, got in pairs
        ),
        "unchecked": sum(got == "unchecked" for _, got in pairs),
        # Of the sentences the checker passed, the share the label passes too.
        "supported_precision": share(sum(label == "supported" for label in passed), len(passed)),
        # The spec's metric both ways: the labels' support share, and the checker's.
        "support_by_label": share(sum(label == "supported" for label, _ in facts), len(facts)),
        "support_by_checker": share(sum(got == "supported" for _, got in facts), len(facts)),
        "confusion": {label: dict(sorted(got.items())) for label, got in confusion.items() if got},
    }


def spotcheck_pairs(files: Iterable[dict]) -> tuple[list[tuple[str, str]], list[str]]:
    """The labelled sentences of spot-check FILES as (human, checker) pairs, and problems."""
    pairs, problems = [], []
    for f in files:
        for part in f.get("parts", []):
            for s in part.get("sentences", []):
                human = s.get("human")
                if human is None:
                    continue
                if human not in HUMAN:
                    problems.append(
                        f"post {f.get('post')} {part.get('part')} sentence {s.get('n')}:"
                        f" human is {human!r}, not one of {', '.join(HUMAN)}"
                    )
                    continue
                pairs.append((human, s["checker"]))
    return pairs, problems
