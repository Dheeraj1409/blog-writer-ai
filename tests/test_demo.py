"""The demo and the sample posts (Topic 15), against a real Postgres, a fake gateway and a fake
WordPress: the demo drives a post from its draft to a WordPress draft, waits for the person at
the final approval and goes on when they approve, a line a stage; a failed stage ends it; a
post written out as a sample: the post as published with its pictures, its scorecard against the
spec's targets, and the index."""

import asyncio
from pathlib import Path

import fakes
import psycopg
import pytest
from pydantic import SecretStr
from test_publish import PASSWORD
from test_scorecard import model
from test_writer import _at_draft

from blogwriter import brand, crypto, db, demo, gateway, jobs, pipeline, report, wordpress
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio

RUNNERS = {"draft": pipeline.draft, "score": pipeline.score, "publish": pipeline.publish}


async def _person(url: str, post_id: int) -> None:
    """A person at the review page: approves the final post once it waits for them."""
    async with await db.connect(url) as conn:
        while True:
            post = await jobs.get(conn, post_id)
            assert post is not None
            if post.state == "waiting":
                await jobs.approve(conn, post_id, {"approved": True, "by": "person", "anyway": []})
                return
            await asyncio.sleep(0.02)


async def test_the_demo_takes_a_post_to_a_wordpress_draft_with_the_person_in_between(
    conn: psycopg.AsyncConnection,
    url: str,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    site = fakes.WordPress()
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway([], reply=model)
    )
    monkeypatch.setattr(
        wordpress, "connect", lambda login, s: wordpress.Site(login, 5, transport=site.transport)
    )
    monkeypatch.setattr(demo, "POLL_S", 0.01)
    wp = settings.model_copy(update={"secret_keys": SecretStr(crypto.new_key("test"))})
    keys = crypto.Keys(wp.secret_keys.get_secret_value())  # type: ignore[union-attr]
    await brand.set_wordpress(conn, keys, "acme", "http://localhost:8090", "blogwriter", PASSWORD)
    post_id = await _at_draft(conn)
    said: list[str] = []
    person = asyncio.create_task(_person(url, post_id))

    out = tmp_path / "demo.md"
    post = await demo.drive(
        conn, wp, post_id, page="http://127.0.0.1:8095", runners=RUNNERS, say=said.append, out=out
    )
    await person

    assert post.state == "done"
    lines = [line.split(" ", 2)[-1] for line in said if line.startswith("- ")]
    # The stages done before it started (this post's brief and outline), then the rest as they
    # finish, the person's turn in between.
    assert [line.split(" (")[0].split(":")[0] for line in lines] == [
        "queued",
        "Researching",
        "Planning",
        "Outline ready for review",
        "Writing and checking",
        "Scoring",
        "Ready for review",
        "Ready for review",
        "Publishing",
    ]
    assert "factual sentences supported" in lines[4] and "claim safety pass" in lines[5]
    assert lines[6] == f"Ready for review: your turn, at http://127.0.0.1:8095/posts/{post_id}"
    assert "approved by person" in lines[7]
    assert "a draft in WordPress: http://localhost:8090/" in lines[8]
    assert said[-1].startswith("Machine time ") and "of the $0.70 cap" in said[-1]
    assert out.read_text() == "\n".join(said) + "\n"

    # Written out as a sample post.
    sample = await report.export(conn, wp, post_id, tmp_path / "samples")
    folder = tmp_path / "samples" / sample.folder
    checked = await pipeline.drafted(conn, post_id)
    cover = checked.pictures.cover  # type: ignore[union-attr]
    post_md = (folder / "post.md").read_text()
    assert post_md.startswith(f'---\ntitle: "{checked.draft.title}"\nslug: {checked.draft.slug}')
    assert f"![{cover.alt}]({cover.file_name})" in post_md  # type: ignore[union-attr]
    assert (folder / cover.file_name).read_bytes()[:2] == b"\xff\xd8"  # type: ignore[union-attr]
    card = (folder / "scorecard.md").read_text()
    assert "| Factual support | 100% of" in card and "| Cost | $0.0" in card
    assert "Nothing fails the checkers." in card and "## How it was made" in card
    assert "| Publishing | 1 |" in card
    index = report.index([sample], wp)
    assert f"[{checked.draft.title}]({sample.folder}/post.md)" in index and "| Drafted |" in index


async def test_a_failed_stage_ends_the_demo(
    conn: psycopg.AsyncConnection, settings: Settings
) -> None:
    async def broken(ctx: jobs.StageContext) -> dict:
        raise jobs.Permanent("the search API key was refused")

    post_id = await jobs.create(conn, brand="acme", topic="Sattu", language="en", target_words=1500)
    said: list[str] = []
    post = await demo.drive(
        conn, settings, post_id, page="p", runners={"research": broken}, say=said.append
    )
    assert post.state == "failed"
    assert said[-2] == ""
    assert said[-3].endswith("failed at Researching: Permanent: the search API key was refused")
