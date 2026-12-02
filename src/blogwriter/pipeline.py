"""Each stage's code, the worker runs it. Approvals have none: a person moves them on
(`blogwriter approve`). Each topic adds its stage here as it's built: research, the outline and
the draft so far, so a post waits at score once its draft is written and checked.

The draft stage ("Writing and checking") is the writer, then the fact-checker; the
claim-checker and the rewrites the checkers ask for come in Topic 9. Its output is the draft and
what the checkers found in it, together, so every later stage (the scorecard, the review page,
the publisher) reads the same verdicts on the same text."""

import psycopg
from pydantic import BaseModel, ConfigDict

from blogwriter import brief as briefs
from blogwriter import factcheck, jobs, outline, research, writer


class Checked(BaseModel):
    """The draft stage's output."""

    model_config = ConfigDict(extra="forbid")

    draft: writer.Draft
    fact_check: factcheck.Report


async def draft(ctx: jobs.StageContext) -> dict:
    research_brief = briefs.Brief.model_validate(await ctx.output("research"))
    made = await writer.write(ctx)
    await ctx.say("checking the facts")
    checked = await factcheck.check(ctx, made, research_brief, await ctx.profile())
    return Checked(draft=made, fact_check=checked).model_dump(mode="json")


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
