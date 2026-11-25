"""Each stage's code, the worker runs it. Approvals have none: a person moves them on
(`blogwriter approve`). Each topic adds its stage here as it's built: research so far, so a post
waits at outline after its brief."""

from blogwriter import research
from blogwriter.jobs import Runner, Stage

RUNNERS: dict[Stage, Runner] = {"research": research.run}
