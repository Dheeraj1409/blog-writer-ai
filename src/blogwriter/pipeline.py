"""Each stage's code, the worker runs it. Approvals have none: a person moves them on
(`blogwriter approve`). Each topic adds its stage here as it's built: research, the outline and
the writer so far, so a post waits at score once its draft is written."""

from blogwriter import outline, research, writer
from blogwriter.jobs import Runner, Stage

RUNNERS: dict[Stage, Runner] = {
    "research": research.run,
    "outline": outline.run,
    "draft": writer.run,
}
