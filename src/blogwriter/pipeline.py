"""Each stage's code, the worker runs it. Approvals have none: a person moves them on
(`blogwriter approve`). Each topic adds its stage here as it's built: research, the outline and
the draft so far, so a post waits at score once its draft is written and checked.

The draft stage ("Writing and checking"): the writer, then the two checkers, then the rewrites
they ask for (the spec's F5):

1. The writer writes every part (writer.write).
2. The fact-checker and the claim-checker read every part.
3. A part with a sentence that is partly or not supported, or risky, goes back to the writer
   with a note per sentence: what no fact states, the claim and a safer wording. Only those
   parts; the rest stand.
4. Both checkers read the rewritten parts. An unchanged part's checks are its saved replies
   (their steps are keyed by the call), so nothing is asked twice.
5. A rewrite that fails more sentences than the text it replaced is dropped: the earlier text
   stands. A small model rewriting can break a sentence that was fine.
6. Steps 3-5 at most MAX_ROUNDS times. What still fails then goes to the person, each sentence
   with what the checkers found (`Checked.problems`); the post moves on to the scorecard either
   way. A sentence no checker answered for is never sent back: a rewrite can't fix the
   checker's silence, so the person reads it.
7. Code's own fix last: a sentence the fact-checker found in lines it doesn't cite cites them.

The output is the draft and what the checkers found in it, together, so every later stage (the
scorecard, the review page, the publisher) reads the same verdicts on the same text."""

from collections import Counter, defaultdict

import psycopg
from pydantic import BaseModel, ConfigDict

from blogwriter import brand, claimcheck, claims, factcheck, jobs, outline, research, writer
from blogwriter import brief as briefs

MAX_ROUNDS = 2  # the spec: after 2 failed rounds, the draft goes to the person


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Problem(_Model):
    """A sentence a checker failed: a note for the writer, and what the person sees."""

    part: str
    n: int
    sentence: str
    fact: factcheck.Verdict | None = None  # partly, unsupported or unchecked
    missing: str = ""  # what no line states
    rules: list[claims.Rule] = []  # the claim rules it breaks
    reasons: list[str] = []
    rewrite: str | None = None  # the claim-checker's safer wording

    @property
    def fixable(self) -> bool:
        """Something a rewrite can fix: not just a checker that gave no verdict."""
        return bool(self.rules) or self.fact in ("partly", "unsupported")


class Round(_Model):
    round: int  # 0: the first draft
    rewritten: list[str] = []  # the parts written again in this round
    kept: list[str] = []  # of them, those whose rewrite failed more: the earlier text stands
    failing: int  # sentences the fact check fails (partly, not supported, unchecked)
    risky: int  # sentences the claim check flags


class Checked(_Model):
    """The draft stage's output."""

    draft: writer.Draft
    fact_check: factcheck.Report
    claim_check: claimcheck.Report
    rounds: list[Round]

    @property
    def problems(self) -> list[Problem]:
        return problems(self.draft, self.fact_check, self.claim_check)

    @property
    def passed(self) -> bool:
        return not self.problems


async def draft(ctx: jobs.StageContext) -> dict:
    research_brief = briefs.Brief.model_validate(await ctx.output("research"))
    made = await outline.approved(ctx.conn, ctx.post.post_id)
    profile = await ctx.profile()
    text = await writer.write(ctx)
    fc, cc = await _check(ctx, text, research_brief, profile)
    rounds = [_round(0, fc, cc)]
    for r in range(1, MAX_ROUNDS + 1):
        found = problems(text, fc, cc)
        notes: dict[str, list[str]] = defaultdict(list)
        for p in found:
            if p.fixable:
                notes[p.part].append(note(p))
        if not notes:
            break
        await ctx.say(f"rewriting {len(notes)} parts for the checkers (round {r} of {MAX_ROUNDS})")
        tried = await writer.rewrite(ctx, made, research_brief, profile, text, notes, r)
        fc2, cc2 = await _check(ctx, tried, research_brief, profile)
        before, after = _fixable(found), _fixable(problems(tried, fc2, cc2))
        worse = [k for k in notes if after[k] > before[k]]
        if worse:
            earlier = [p for p in text.parts if p.key in worse]
            tried = writer.swap(made, research_brief, profile, tried, earlier)
            fc2, cc2 = await _check(ctx, tried, research_brief, profile)  # saved: no calls
        text, fc, cc = tried, fc2, cc2
        rounds.append(_round(r, fc, cc, list(notes), worse))
    text, fc = relink(made, research_brief, profile, text, fc)
    left = sum(p.fixable for p in problems(text, fc, cc))
    if left:
        await ctx.say(f"{left} sentences still fail the checkers: for the person")
    return Checked(draft=text, fact_check=fc, claim_check=cc, rounds=rounds).model_dump(mode="json")


async def _check(
    ctx: jobs.StageContext, text: writer.Draft, b: briefs.Brief, profile: brand.Profile
) -> tuple[factcheck.Report, claimcheck.Report]:
    # One after the other: on one CPU, calls at once only queue in Ollama, past the gateway's
    # timeout (Topic 4).
    await ctx.say("checking the facts")
    fc = await factcheck.check(ctx, text, b, profile)
    await ctx.say("checking the claims")
    return fc, await claimcheck.check(ctx, text, profile)


def problems(text: writer.Draft, fc: factcheck.Report, cc: claimcheck.Report) -> list[Problem]:
    """The sentences either checker fails, in reading order."""
    found: dict[tuple[str, int], Problem] = {}
    for c in fc.checks:
        if c.failing:
            found[c.part, c.n] = Problem(
                part=c.part, n=c.n, sentence=c.sentence, fact=c.verdict, missing=c.missing
            )
    for f in cc.risky:
        p = found.get((f.part, f.n)) or Problem(part=f.part, n=f.n, sentence=f.sentence)
        found[f.part, f.n] = p.model_copy(
            update={"rules": f.rules, "reasons": f.reasons, "rewrite": f.rewrite}
        )
    order = {p.key: i for i, p in enumerate(text.parts)}
    return sorted(found.values(), key=lambda p: (order.get(p.part, len(order)), p.n))


def note(p: Problem) -> str:
    """What the writer is told about P's sentence."""
    out = [f'"{p.sentence}"']
    if p.fact == "partly":
        out.append(
            f"A fact states part of it, not: {p.missing or 'the rest'}. Keep only what a fact"
            " states."
        )
    elif p.fact == "unsupported":
        missing = f" ({p.missing})" if p.missing else ""
        out.append(
            f"No fact you were given states it{missing}. State only what a fact states, with"
            " its id, or leave it out."
        )
    if p.rules:
        out.append(f"A claim the brand may not make: it {claims.RULES[p.rules[0]]}.")
        out.append(
            f'Say it with no claim, for example: "{p.rewrite}"'
            if p.rewrite
            else "Say it with no claim, or leave it out."
        )
    return " ".join(out)


def _fixable(found: list[Problem]) -> Counter[str]:
    return Counter(p.part for p in found if p.fixable)


def _round(
    n: int,
    fc: factcheck.Report,
    cc: claimcheck.Report,
    rewritten: list[str] | None = None,
    kept: list[str] | None = None,
) -> Round:
    return Round(
        round=n,
        rewritten=rewritten or [],
        kept=kept or [],
        failing=len(fc.failing),
        risky=len(cc.risky),
    )


def relink(
    made: outline.Outline,
    b: briefs.Brief,
    profile: brand.Profile,
    text: writer.Draft,
    fc: factcheck.Report,
) -> tuple[writer.Draft, factcheck.Report]:
    """TEXT with each sentence the fact-checker supports by lines it doesn't cite (miscited), or
    citing none (uncited), citing those lines; FC's checks to match. Only Supported: a partly
    supported sentence is a problem still, its citation the person's to judge."""
    cite: dict[str, dict[int, list[str]]] = defaultdict(dict)
    for c in fc.checks:
        if c.verdict == "supported" and (c.miscited or c.uncited):
            cite[c.part][c.n] = c.evidence
    if not cite:
        return text, fc
    parts = [writer.relink(p, cite[p.key]) for p in text.parts if p.key in cite]
    text = writer.swap(made, b, profile, text, parts)
    checks = []
    for c in fc.checks:
        if (ids := cite.get(c.part, {}).get(c.n)) is not None:
            was = f" in place of {', '.join(c.cited)}" if c.cited else ""
            c = c.model_copy(
                update={"cited": ids, "notes": [*c.notes, f"code cited {', '.join(ids)}{was}"]}
            )
        checks.append(c)
    n = sum(len(v) for v in cite.values())
    notes = [*fc.notes, f"code cited the lines the checker found for {n} sentences"]
    return text, fc.model_copy(update={"checks": checks, "notes": notes})


async def drafted(conn: psycopg.AsyncConnection, post_id: int) -> Checked:
    """A post's checked draft, once the draft stage has finished."""
    made = await outline.output(conn, post_id, "draft")
    if made is None:
        raise ValueError(f"post {post_id} has no draft yet")
    return Checked.model_validate(made)


RUNNERS: dict[jobs.Stage, jobs.Runner] = {
    "research": research.run,
    "outline": outline.run,
    "draft": draft,
}
