"""Each stage's code, the worker runs it. Approvals have none: a person moves them on
(`blogwriter approve`). Each topic adds its stage here as it's built; none is yet (research
comes with Topic 4), so a queued post waits at research."""

from blogwriter.jobs import Runner, Stage

RUNNERS: dict[Stage, Runner] = {}
