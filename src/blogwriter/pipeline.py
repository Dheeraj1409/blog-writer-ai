"""Each stage's code, the worker runs it. Approvals have none: a person moves them on
(`blogwriter approve`). Each topic adds its stage here as it's built: research, the outline, the
draft and the scorecard so far, so a post waits at the final approval once it's scored.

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

The images (F6, images.py) are made beside all of that, from the start: they need only the
approved outline, and the image provider isn't the model the writer waits on (the spec: "the image
agent creates the images and alt text while step 5 runs"). Their alt text and captions are one
model call after the writer's last, since on a local CPU model a call beside the writer's would
only queue behind it. An image provider that fails for a while (a rate limit, an outage) fails
the stage once the writer's work is saved, so the stage's next run makes only the images.

The output is the draft, what the checkers found in it and the pictures, together, so every later
stage (the scorecard, the review page, the publisher) reads the same verdicts on the same text.

A person's edit at the final approval (review.py) sends the post back here: the stage then checks
the person's latest revision instead of writing (_recheck). Both checkers read the parts they
changed; a part they left alone keeps its checks, so only what they changed is asked. Nothing
is written again: the person's words stand, and what the checkers find goes back to them.

The score stage ("Scoring"): the scorecard (F7, scorecard.py) of that output: code's checks, the
voice judged against the brand's samples (one call), claim safety and the list of fixes, and the
brand's live posts to link in "Read next", from its WordPress.

The publish stage ("Publishing"), after the person's final approval: the post saved as a draft
on the brand's WordPress, its images in the media library (F8, publisher.py). An eval run's
post never gets here; placeholder pictures go to a local site only."""

import asyncio
import contextlib
from collections import Counter, defaultdict

import httpx2 as httpx
import psycopg
from pydantic import BaseModel, ConfigDict

from blogwriter import (
    brand,
    claimcheck,
    claims,
    factcheck,
    images,
    jobs,
    outline,
    publisher,
    research,
    scorecard,
    voicematch,
    wordpress,
    writer,
)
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
    pictures: images.Pictures | None = None  # None: drafted before images were built (Topic 10)
    revision: int = 0  # the person's edit it checks (review.py); 0: the writer's draft

    @property
    def problems(self) -> list[Problem]:
        return problems(self.draft, self.fact_check, self.claim_check)

    @property
    def passed(self) -> bool:
        return not self.problems


async def draft(ctx: jobs.StageContext) -> dict:
    if (edit := await revision(ctx.conn, ctx.post.post_id)) is not None:
        return await _recheck(ctx, *edit)
    research_brief = briefs.Brief.model_validate(await ctx.output("research"))
    made = await outline.approved(ctx.conn, ctx.post.post_id)
    profile = await ctx.profile()
    making = asyncio.create_task(images.make(ctx, made, research_brief, profile))
    try:
        text, fc, cc, rounds = await _write_and_check(ctx, made, research_brief, profile)
    except BaseException:
        making.cancel()
        with contextlib.suppress(BaseException):
            await making
        raise
    await ctx.say("writing the pictures' alt text and captions")
    pictures = await images.describe(ctx, await making, made, research_brief, profile)
    return Checked(
        draft=text, fact_check=fc, claim_check=cc, rounds=rounds, pictures=pictures
    ).model_dump(mode="json")


async def revision(conn: psycopg.AsyncConnection, post_id: int) -> tuple[int, writer.Draft] | None:
    """The person's latest edit of the draft (review.py), if they made one."""
    cur = await conn.execute(
        "SELECT n, draft FROM revisions WHERE post_id = %s AND n > 0 ORDER BY n DESC LIMIT 1",
        (post_id,),
    )
    row = await cur.fetchone()
    return None if row is None else (row[0], writer.Draft.model_validate(row[1]))


async def _recheck(ctx: jobs.StageContext, n: int, edited: writer.Draft) -> dict:
    """Revision N, the person's EDITED draft, checked (see the module docstring). The rounds and
    the pictures are the stage's last output's: the edit changes neither."""
    last = await ctx.last("draft")
    if last is None:
        raise jobs.Permanent(f"revision {n} has no checked draft to start from")
    base = Checked.model_validate(last)
    research_brief = briefs.Brief.model_validate(await ctx.output("research"))
    profile = await ctx.profile()
    before = {p.key: p for p in base.draft.parts}
    changed = [p.key for p in edited.parts if before.get(p.key) != p]
    fc = base.fact_check
    if changed:
        await ctx.say(f"checking the facts of what you changed: {', '.join(changed)}")
        only = edited.model_copy(update={"parts": [p for p in edited.parts if p.key in changed]})
        new = await factcheck.check(ctx, only, research_brief, profile)
        fc = factcheck.merge(fc, new, [p.key for p in edited.parts], changed)
    # Every part: the claim-checker's call doesn't carry the citations, so a part left alone
    # answers from its saved step.
    await ctx.say("checking the claims")
    cc = await claimcheck.check(ctx, edited, profile)
    left = sum(p.fixable for p in problems(edited, fc, cc))
    await ctx.say(f"your edit: {left} sentences fail the checkers" if left else "your edit passes")
    return Checked(
        draft=edited,
        fact_check=fc,
        claim_check=cc,
        rounds=base.rounds,
        pictures=base.pictures,
        revision=n,
    ).model_dump(mode="json")


async def _write_and_check(
    ctx: jobs.StageContext,
    made: outline.Outline,
    research_brief: briefs.Brief,
    profile: brand.Profile,
) -> tuple[writer.Draft, factcheck.Report, claimcheck.Report, list[Round]]:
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
    return text, fc, cc, rounds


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


async def drafted(conn: psycopg.AsyncConnection, post_id: int, *, last: bool = False) -> Checked:
    """A post's checked draft, once the draft stage has finished; LAST: the last one, while the
    stage runs again for an edit too."""
    made = await outline.output(conn, post_id, "draft", last=last)
    if made is None:
        raise ValueError(f"post {post_id} has no draft yet")
    return Checked.model_validate(made)


async def score(ctx: jobs.StageContext) -> dict:
    checked = Checked.model_validate(await ctx.output("draft"))
    research_brief = briefs.Brief.model_validate(await ctx.output("research"))
    profile = await ctx.profile()
    pictures = checked.pictures
    if pictures is not None:
        pictures = await images.picked(ctx.conn, ctx.post.post_id, pictures)
    await ctx.say("judging the voice against the brand's samples")
    voice_match = await voicematch.judge(ctx, checked.draft, profile)
    related, site, notes = await _related(ctx, checked.draft, research_brief)
    card = scorecard.score(
        checked, research_brief, profile, pictures, voice_match, related, site, notes
    )
    return card.model_dump(mode="json")


async def _related(
    ctx: jobs.StageContext, d: writer.Draft, b: briefs.Brief
) -> tuple[list[scorecard.Related], str | None, list[str]]:
    """Up to MAX_RELATED of the brand's live posts for "Read next": the site's own search for
    the main keyword, then the subject. Its site's address, so its links count as the brand's.
    None of it for an eval post: a run doesn't depend on what the site holds that day. A site
    that doesn't answer leaves the list empty, with a note: links are worth no failed post."""
    if ctx.post.eval_run is not None:
        return [], None, []
    try:
        login = await wordpress.login(ctx.conn, ctx.settings, ctx.post.brand)
    except ValueError as e:
        return [], None, [f"no posts of the brand's to link in Read next: {e}"]
    queries = list(dict.fromkeys(q for q in [d.main_keyword, *b.subject[:1]] if q))

    async def search() -> list[dict]:
        found: dict[str, dict] = {}
        async with wordpress.connect(login, ctx.settings) as site:
            for q in queries:
                for p in await site.published(q, scorecard.MAX_RELATED + 3):
                    title = wordpress.text(p["title"])
                    found.setdefault(p["link"], {"title": title, "url": p["link"]})
                if len(found) >= scorecard.MAX_RELATED:
                    break
        return list(found.values())[: scorecard.MAX_RELATED]

    await ctx.say("looking for the brand's posts to link")
    try:
        found = await ctx.step("related", search)
    except (httpx.HTTPError, wordpress.WordPressError) as e:
        error = str(e) or type(e).__name__
        return [], login.url, [f"couldn't list the brand's posts on {login.url} ({error})"]
    notes = [] if found else [f"no live post on {login.url} matches {' or '.join(queries)}"]
    return [scorecard.Related.model_validate(r) for r in found], login.url, notes


async def publish(ctx: jobs.StageContext) -> dict:
    post = ctx.post
    if post.eval_run is not None:
        raise jobs.Permanent("an eval run's post is never published")
    checked = Checked.model_validate(await ctx.output("draft"))
    card = scorecard.Scorecard.model_validate(await ctx.output("score"))
    profile = await ctx.profile()
    try:
        login = await wordpress.login(ctx.conn, ctx.settings, post.brand)
    except ValueError as e:
        raise jobs.Permanent(str(e)) from None
    pictures = checked.pictures
    if pictures is not None:
        pictures = await images.picked(ctx.conn, post.post_id, pictures)
        if pictures.placeholder and not wordpress.local(login.url):
            raise jobs.Permanent(
                f"the pictures are placeholders, and {login.url} isn't a local site: make them"
                " with an image model (IMAGE_PROVIDER)"
            )
    data = {
        p.key: await images.image(ctx.conn, p.image.image_id)
        for p in (pictures.pictures if pictures is not None else [])
        if p.image is not None
    }
    k = publisher.key(post)
    async with wordpress.connect(login, ctx.settings) as site:
        try:
            done = await publisher.send(
                site, k, checked.draft, pictures, data, card.related, profile, ctx.say
            )
        except jobs.LeaseLost:
            raise  # another worker has the post: what's on the site is its business now
        except Exception as e:
            last = isinstance(e, jobs.Permanent) or post.attempts >= ctx.settings.max_attempts
            left = await publisher.left_behind(site, k, post.post_id, delete=last)
            message = f"{type(e).__name__}: {str(e) or 'no message'}; {left}"
            raise (jobs.Permanent if last else publisher.Failed)(message) from e
    return done.model_dump(mode="json")


async def published(conn: psycopg.AsyncConnection, post_id: int) -> publisher.Published:
    """Where a post was published, once the publish stage has finished."""
    made = await outline.output(conn, post_id, "publish")
    if made is None:
        raise ValueError(f"post {post_id} isn't published yet")
    return publisher.Published.model_validate(made)


async def scored(
    conn: psycopg.AsyncConnection, post_id: int, *, last: bool = False
) -> scorecard.Scorecard:
    """A post's scorecard, once the score stage has finished; LAST: the last one, finished or
    not."""
    made = await outline.output(conn, post_id, "score", last=last)
    if made is None:
        raise ValueError(f"post {post_id} has no scorecard yet")
    return scorecard.Scorecard.model_validate(made)


RUNNERS: dict[jobs.Stage, jobs.Runner] = {
    "research": research.run,
    "outline": outline.run,
    "draft": draft,
    "score": score,
    "publish": publish,
}
