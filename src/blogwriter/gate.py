"""The gate: `blogwriter eval gate` holds the saved eval runs (evals/runs/) to the floors and
ceilings in evals/gate.yaml, and fails (exit 1) when a change made them worse. It reads files
only, no model and no Postgres, so CI runs it in a second. The evals run where the models are
(hours on this laptop's CPU, minutes with a hosted model), and their runs are committed with the
change they measured, like a lock file. Project 2's gate, without its paired test: with 20
topics, a sign test can't tell one topic's noise from a real change.

A check fails when:
- its run is missing, or stale: made from another version of its test set, or with a prompt (or
  claim-rule) version the code no longer has. A change to either must come with a fresh run;
  tests/test_versions.py makes a changed prompt bump its version.
- its metric is past the floor or ceiling, or missing (a stage the run didn't reach).
Targets are the spec's numbers, reported only. `blocking: false` checks are reported only too."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

from blogwriter import evals

GATE = Path("evals/gate.yaml")
SETS = {
    "topics": evals.TOPICS,
    "risky": evals.RISKY,
    "factcheck": evals.FACTCHECK,
    "voice": evals.VOICE,
}


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run: str  # a file in evals/runs/, without .json
    metric: str  # a path into the run's summary: "missed", "research.checks.sources"
    floor: float | None = None  # fails below
    ceiling: float | None = None  # fails above
    target: float | None = None  # the spec's; reported
    blocking: bool = True
    note: str | None = None

    @model_validator(mode="after")
    def _one_bound(self) -> "Check":
        if (self.floor is None) == (self.ceiling is None):
            raise ValueError(f"{self.run} {self.metric}: give a floor or a ceiling")
        return self


class Gate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checks: list[Check]


@dataclass(frozen=True, slots=True)
class Result:
    check: Check
    value: float | None
    ok: bool
    why: str  # what failed, or ""


def load(path: Path = GATE) -> Gate:
    return Gate.model_validate(yaml.safe_load(path.read_text()))


def stale(run: dict) -> list[str]:
    """Why RUN no longer measures the code and test sets as they are."""
    why = []
    testset = SETS.get(run.get("set", ""))
    if testset is None:
        why.append(f"no test set {run.get('set')!r}")
    elif run.get("testset_sha256") != evals.sha256(testset):
        why.append(f"{testset} changed since the run")
    for prompt, seen in run.get("versions", {}).items():
        now = evals.VERSIONS.get(prompt)
        if now is not None and seen != [now]:
            why.append(f"made with {prompt} v{', v'.join(seen)}; the code has v{now}")
    return why


def metric(run: dict, path: str) -> Any:
    value: Any = run["summary"]
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def judge(gate: Gate, folder: Path = evals.RUNS) -> list[Result]:
    results = []
    runs: dict[str, dict | None] = {}
    for c in gate.checks:
        if c.run not in runs:
            path = folder / f"{c.run}.json"
            runs[c.run] = json.loads(path.read_text()) if path.exists() else None
        run = runs[c.run]
        if run is None:
            results.append(Result(c, None, False, f"no run {c.run}: run the eval and save it"))
            continue
        if why := stale(run):
            results.append(Result(c, None, False, "stale: " + "; ".join(why)))
            continue
        value = metric(run, c.metric)
        if not isinstance(value, int | float):
            results.append(Result(c, None, False, f"the run has no {c.metric}"))
        elif c.floor is not None and value < c.floor:
            results.append(Result(c, value, False, f"{value} is below the floor {c.floor}"))
        elif c.ceiling is not None and value > c.ceiling:
            results.append(Result(c, value, False, f"{value} is above the ceiling {c.ceiling}"))
        else:
            results.append(Result(c, value, True, ""))
    return results
