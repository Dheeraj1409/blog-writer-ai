"""The gate over saved runs: floors and ceilings, stale runs, missing runs and metrics, checks that
only report; and the committed evals/gate.yaml against the committed runs."""

import json
from pathlib import Path

import pytest

from blogwriter import evals, gate


def _run(folder: Path, name: str = "claims", **changes: object) -> None:
    run = {
        "name": name,
        "set": "risky",
        "testset_sha256": evals.sha256(evals.RISKY),
        "versions": {"claim-rules": [evals.VERSIONS["claim-rules"]]},
        "summary": {"missed": 2, "by_language": {"en": {"recall": 0.9}}},
    } | changes
    folder.mkdir(exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps(run))


def _judge(folder: Path, *checks: dict) -> list[tuple[bool, str]]:
    results = gate.judge(gate.Gate.model_validate({"checks": list(checks)}), folder)
    return [(r.ok, r.why) for r in results]


def test_a_run_inside_its_bounds_passes_and_one_past_them_fails(tmp_path: Path) -> None:
    _run(tmp_path)
    assert _judge(
        tmp_path,
        {"run": "claims", "metric": "missed", "ceiling": 2},
        {"run": "claims", "metric": "by_language.en.recall", "floor": 0.9},
        {"run": "claims", "metric": "missed", "ceiling": 1},
        {"run": "claims", "metric": "by_language.en.recall", "floor": 0.95},
    ) == [
        (True, ""),
        (True, ""),
        (False, "2 is above the ceiling 1.0"),
        (False, "0.9 is below the floor 0.95"),
    ]


def test_a_missing_run_or_metric_fails(tmp_path: Path) -> None:
    _run(tmp_path)
    results = _judge(
        tmp_path,
        {"run": "nope", "metric": "missed", "ceiling": 0},
        {"run": "claims", "metric": "research.checklist", "floor": 0.9},
    )
    assert [ok for ok, _ in results] == [False, False]
    assert "no run nope" in results[0][1] and "no research.checklist" in results[1][1]


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"testset_sha256": "old"}, "evals/risky.yaml changed since the run"),
        ({"versions": {"claim-rules": ["0"]}}, "made with claim-rules v0"),
        ({"set": "other"}, "no test set 'other'"),
    ],
)
def test_a_stale_run_fails(tmp_path: Path, changes: dict, why: str) -> None:
    _run(tmp_path, **changes)
    ((ok, reason),) = _judge(tmp_path, {"run": "claims", "metric": "missed", "ceiling": 9})
    assert not ok and reason.startswith("stale") and why in reason


def test_a_check_needs_one_bound() -> None:
    with pytest.raises(ValueError, match="a floor or a ceiling"):
        gate.Check(run="r", metric="m")
    with pytest.raises(ValueError, match="a floor or a ceiling"):
        gate.Check(run="r", metric="m", floor=1, ceiling=2)


def test_the_committed_runs_pass_the_committed_gate() -> None:
    """A change to the claim rules or the risky drafts must come with a fresh run that still
    passes. A check that isn't blocking (the voice judge against ratings no one has given yet)
    is reported only, as `eval gate` reports it."""
    results = gate.judge(gate.load())
    assert results
    blocked = [
        (r.check.run, r.check.metric, r.why) for r in results if not r.ok and r.check.blocking
    ]
    assert blocked == []
