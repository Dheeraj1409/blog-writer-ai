"""Prompt versions can't go stale: each prompt's text, and the claim rules' patterns, are pinned
here. Eval runs record the versions they were made with, and `blogwriter eval gate` fails a run
whose versions aren't the code's. A prompt edited without bumping its version would slip past
that, so this test fails first.

Changed a prompt on purpose? Bump its version constant, put the new hash below, and run its
evals again. Only the system prompt and the reply's schema are pinned; the user message each
call builds in code isn't."""

import hashlib
import json

import pytest

from blogwriter import (
    claimcheck,
    claims,
    factcheck,
    images,
    outline,
    research,
    voice,
    voicematch,
    writer,
)


def digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:16]


def prompt(system: str, schema: dict) -> str:
    return digest(system, json.dumps(schema, sort_keys=True))


@pytest.mark.parametrize(
    ("name", "version", "text", "pinned"),
    [
        ("research-plan", research.PLAN_VERSION, prompt(research.PLAN_SYSTEM, research.PLAN_SCHEMA),
         ("2", "e967bef7d1114435")),
        ("research-facts", research.FACTS_VERSION,
         prompt(research.FACTS_SYSTEM, research.FACTS_SCHEMA), ("2", "307b3bc7806dd1db")),
        ("research-coverage", research.COVERAGE_VERSION,
         prompt(research.COVERAGE_SYSTEM, research.COVERAGE_SCHEMA), ("1", "b597b81a7d448888")),
        ("research-angle", research.ANGLE_VERSION,
         prompt(research.ANGLE_SYSTEM, research.ANGLE_SCHEMA), ("1", "58862846f1d35cb3")),
        ("voice", voice.PROMPT_VERSION, prompt(voice.SYSTEM, voice.SCHEMA),
         ("1", "dc0c95b98e3fa68e")),
        ("outline", outline.OUTLINE_VERSION,
         prompt(outline.OUTLINE_SYSTEM, outline.OUTLINE_SCHEMA), ("1", "0bc7c15ee61bff27")),
        # The writer replies in prose: its task lines and languages are pinned with its system.
        ("write", writer.WRITE_VERSION,
         digest(writer.WRITE_SYSTEM, json.dumps(writer.LANGUAGES, sort_keys=True),
                json.dumps(writer.TASKS, sort_keys=True), writer.NO_FACTS, writer.CITE),
         ("2", "b34486d7a21a3b32")),
        ("factcheck", factcheck.FACTCHECK_VERSION,
         prompt(factcheck.FACTCHECK_SYSTEM, factcheck.FACTCHECK_SCHEMA), ("2", "38eea4719be500a5")),
        # The claim rules' descriptions are in its system prompt: a change to one changes it.
        ("claimcheck", claimcheck.CLAIMCHECK_VERSION,
         prompt(claimcheck.CLAIMCHECK_SYSTEM, claimcheck.CLAIMCHECK_SCHEMA),
         ("1", "d3af72ba04fc5e3e")),
        ("rewrite", writer.REWRITE_VERSION, digest(writer.REWRITE), ("1", "3a2d8bc68befa728")),
        # The image prompt is code's template: its fixed lines are pinned.
        ("images", images.IMAGES_VERSION,
         digest(images.RULES, json.dumps(images.PEOPLE, sort_keys=True)),
         ("1", "0e7c8b502de76260")),
        ("pictures", images.WORDS_VERSION, prompt(images.WORDS_SYSTEM, images.WORDS_SCHEMA),
         ("1", "7fd7c00834922e07")),
        # The rubric's levels are in its system prompt: a change to one changes it.
        ("voice-match", voicematch.JUDGE_VERSION,
         prompt(voicematch.JUDGE_SYSTEM, voicematch.JUDGE_SCHEMA), ("2", "3ba585689929b0ad")),
        ("claim-rules", claims.RULES_VERSION, digest(json.dumps(claims.PATTERNS, sort_keys=True)),
         ("1", "5632cb551c160b10")),
    ],
)  # fmt: skip
def test_each_prompt_matches_its_version(
    name: str, version: str, text: str, pinned: tuple[str, str]
) -> None:
    assert (version, text) == pinned, f"{name} changed: bump its version and pin the new hash"
