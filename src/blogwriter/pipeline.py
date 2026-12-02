"""Each stage's code, the worker runs it. Approvals have none: a person moves them on
(`blogwriter approve`). Each topic adds its stage here as it's built: research and the outline so
far, so a post waits at draft once its outline is approved."""

from blogwriter import outline, research
from blogwriter.jobs import Runner, Stage

RUNNERS: dict[Stage, Runner] = {"research": research.run, "outline": outline.run}
