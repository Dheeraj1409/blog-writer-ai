"""The review (Topic 13): what a person does at the two approvals, the same from the review page
(app.py) and the CLI.

At the outline: approve it as it is or as edited (outline.approve), or send it back to the
planner with a note (outline.replan).

At the final approval: pick each picture's option (images.pick), edit the text (revise), approve
(approve_final).

An edit is the person's title, meta description, slug, and any part's heading and text, with
[f3] citing a fact as the writer's text does. Code reads it at once: a fact the brief doesn't
have or an empty part refuses it, and the writer's own checks (the claim rules, avoid words,
numbers the sources don't have) run as on the writer's text. It's saved as a revision, and the
post goes back to the draft stage (jobs.rewind): both checkers read the parts that changed (the
rest answer from their saved steps), the scorecard is made again, and the post waits for
approval again. So no text reaches WordPress that the checkers didn't read, the person's
included.

Approving the final post records the spec's human edit effort (target: under 15%): the share of
the words of the writer's draft, revision 0, that the person changed (effort)."""

import difflib
from collections.abc import Mapping
from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict

from blogwriter import brand, claims, jobs, outline, pipeline, scorecard, voice, writer
from blogwriter import brief as briefs

EFFORT_TARGET = 0.15  # the spec: under 15% of the words changed before approving
MAX_TITLE = 120  # characters; outline.MAX_TITLE (60) is where search results cut it, a note


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Invalid(ValueError):
    """An edit that can't be saved, with every reason."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


class MustFix(ValueError):
    """The final approval asked for without "anyway", while the scorecard lists fixes to make
    before publishing."""

    def __init__(self, fixes: list[scorecard.Fix]) -> None:
        super().__init__(f"the scorecard lists {len(fixes)} fixes before publishing")
        self.fixes = fixes


class Effort(_Model):
    """How much of the writer's draft a person changed."""

    words: int  # in the writer's draft: the title, meta description, headings and text
    changed: int  # words replaced, cut or added
    share: float  # changed / words


class Revision(_Model):
    n: int
    changed: list[str]  # title, meta, slug, the parts' keys
    created_at: datetime


# Edits


def apply(
    current: writer.Draft,
    form: Mapping[str, str],
    made: outline.Outline,
    research: briefs.Brief,
    profile: brand.Profile,
) -> tuple[writer.Draft, list[str]]:
    """CURRENT with the person's FORM (title, meta_description, slug, heading:<part>,
    text:<part>; a field left out stays as it is), and what changed. Invalid if it can't be
    published. The post is made again from its parts as the writer makes it: links from the
    citations, the headings, the call to action (MADE's), the sources."""
    errors: list[str] = []
    changed: list[str] = []
    update: dict = {}
    title = " ".join(form.get("title", current.title).split())
    if title != current.title:
        changed.append("title")
        update["title"] = title
        if not title:
            errors.append("the title is empty")
        elif len(title) > MAX_TITLE:
            errors.append(f"the title is {len(title)} characters; at most {MAX_TITLE}")
    meta = " ".join(form.get("meta_description", current.meta_description).split())
    if meta != current.meta_description:
        changed.append("meta")
        update["meta_description"] = meta
        if not meta:
            errors.append("the meta description is empty")
        elif len(meta) > outline.MAX_META:
            errors.append(
                f"the meta description is {len(meta)} characters; the spec wants under 155"
            )
    slug = form.get("slug", current.slug).strip()
    if slug != current.slug:
        slug = outline.slugify(slug) if slug else ""
        if slug != current.slug:
            changed.append("slug")
            update["slug"] = slug
        if not slug:
            errors.append("the slug is empty")
    parts = []
    for p in current.parts:
        text = form.get(f"text:{p.key}", p.text).replace("\r\n", "\n").strip()
        heading = p.heading
        if p.heading is not None:
            heading = " ".join(form.get(f"heading:{p.key}", p.heading).split())
        if text == p.text and heading == p.heading:
            parts.append(p)
            continue
        part, wrong = writer.edited(p, text, heading, research)
        parts.append(part)
        changed.append(p.key)
        errors += wrong
    if errors:
        raise Invalid(errors)
    if not changed:
        raise Invalid(["nothing changed"])
    draft = current.model_copy(update=update | {"parts": parts})
    if any(p.key in changed for p in parts):
        markdown, cited = writer.render(made, parts, research)
        draft = draft.model_copy(
            update={
                "markdown": markdown,
                "sources": cited,
                "words": sum(p.words for p in parts),
                "issues": writer.review(parts, research, profile),
            }
        )
    return draft.model_copy(update={"notes": writer.notes(draft)}), changed


async def revise(conn: psycopg.AsyncConnection, post_id: int, form: Mapping[str, str]) -> Revision:
    """Saves the person's edit of the draft POST_ID waits with at its final approval, and sends
    the post back to be checked (see the module docstring)."""
    post = await jobs.get(conn, post_id)
    if post is None or (post.stage, post.state) != ("approve_final", "waiting"):
        raise ValueError(f"post {post_id} isn't waiting for its final approval")
    checked = await pipeline.drafted(conn, post_id)
    research = briefs.Brief.model_validate(await outline.output(conn, post_id, "research"))
    made = await outline.approved(conn, post_id)
    _, profile = await brand.get(conn, post.brand, post.profile_version)
    draft, changed = apply(checked.draft, form, made, research, profile)
    async with conn.transaction():
        await jobs.rewind(conn, post_id, "draft", gate="approve_final")
        # The writer's draft, with the first edit: the "before" of the edit effort.
        await conn.execute(
            "INSERT INTO revisions (post_id, n, draft) VALUES (%s, 0, %s) ON CONFLICT DO NOTHING",
            (post_id, Jsonb(checked.draft.model_dump(mode="json"))),
        )
        cur = await conn.execute(
            "INSERT INTO revisions (post_id, n, draft, changed)"
            " SELECT %s, max(n) + 1, %s, %s FROM revisions WHERE post_id = %s"
            " RETURNING n, changed, created_at",
            (post_id, Jsonb(draft.model_dump(mode="json")), changed, post_id),
        )
        n, changed, created_at = await cur.fetchone()  # type: ignore[misc]
    return Revision(n=n, changed=changed, created_at=created_at)


async def revisions(conn: psycopg.AsyncConnection, post_id: int) -> list[Revision]:
    """The person's edits of POST_ID's draft, the first first."""
    cur = await conn.execute(
        "SELECT n, changed, created_at FROM revisions WHERE post_id = %s AND n > 0 ORDER BY n",
        (post_id,),
    )
    return [Revision(n=n, changed=c, created_at=at) for n, c, at in await cur.fetchall()]


# The edit effort


def words(d: writer.Draft) -> list[str]:
    """The words a reader reads that the writer wrote: the title, the meta description, the
    headings and the text (no citations, links' addresses or Markdown). The call to action and
    the sources list are code's."""
    texts = [d.title, d.meta_description]
    for p in d.parts:
        texts += [p.heading or "", writer.plain(p.text)]
    return [w for t in texts for w in voice.words(claims.plain(t))]


def effort(before: writer.Draft, after: writer.Draft) -> Effort:
    """The words of BEFORE that AFTER changes, word by word: a word replaced, cut or added
    counts once (so 3 words replaced by 5 count 5), and a word moved counts twice (cut, added).
    Case counts: "sattu" made "Sattu" is an edit."""
    a, b = words(before), words(after)
    found = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    changed = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in found if tag != "equal")
    return Effort(words=len(a), changed=changed, share=round(changed / len(a), 3) if a else 0.0)


async def effort_of(conn: psycopg.AsyncConnection, post_id: int, after: writer.Draft) -> Effort:
    """AFTER against POST_ID's writer's draft (revision 0); no revision: nothing changed."""
    cur = await conn.execute("SELECT draft FROM revisions WHERE post_id = %s AND n = 0", (post_id,))
    row = await cur.fetchone()
    return effort(after if row is None else writer.Draft.model_validate(row[0]), after)


# The final approval


async def approve_final(conn: psycopg.AsyncConnection, post_id: int, *, anyway: bool) -> dict:
    """Approves the post POST_ID waits with at its final approval, and returns the record: who,
    the revision approved, the edit effort, and the fixes before publishing it was approved
    past (ANYWAY; without it they refuse the approval: MustFix)."""
    post = await jobs.get(conn, post_id)
    if post is None or (post.stage, post.state) != ("approve_final", "waiting"):
        raise ValueError(f"post {post_id} isn't waiting for its final approval")
    if post.eval_run is not None:
        raise ValueError(f"post {post_id} is an eval run's: it isn't published")
    must = (await pipeline.scored(conn, post_id)).must
    if must and not anyway:
        raise MustFix(must)
    checked = await pipeline.drafted(conn, post_id)
    record = {
        "approved": True,
        "by": "person",
        "revision": checked.revision,
        "effort": (await effort_of(conn, post_id, checked.draft)).model_dump(),
        "anyway": [f.model_dump() for f in must],
    }
    await jobs.approve(conn, post_id, record, gate="approve_final")
    return record


async def efforts(conn: psycopg.AsyncConnection) -> list[tuple[int, str, Effort]]:
    """Each approved post's edit effort (not eval posts): (post, topic, effort)."""
    cur = await conn.execute(
        "SELECT p.post_id, p.topic, r.output -> 'effort' FROM stage_runs r JOIN posts p"
        " USING (post_id) WHERE r.stage = 'approve_final' AND r.finished_at IS NOT NULL"
        " AND p.eval_run IS NULL AND r.output ? 'effort' ORDER BY p.post_id"
    )
    return [(i, topic, Effort.model_validate(e)) for i, topic, e in await cur.fetchall()]
