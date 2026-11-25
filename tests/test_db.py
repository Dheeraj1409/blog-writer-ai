"""The schema against a real Postgres: migrations apply once, and the constraints hold."""

import psycopg
import pytest

from blogwriter import brand, db, jobs

pytestmark = pytest.mark.anyio


async def test_migrations_apply_once(url: str) -> None:
    assert await db.migrate(url) == ["0001_init.sql"]
    assert await db.migrate(url) == []


async def _post(conn: psycopg.AsyncConnection) -> int:
    return await jobs.create(conn, brand="acme", topic="Sattu", language="en", target_words=1500)


async def test_the_schema_takes_every_stage_and_only_those(conn: psycopg.AsyncConnection) -> None:
    post_id = await _post(conn)
    for stage in jobs.STAGES:
        await conn.execute("UPDATE posts SET stage = %s WHERE post_id = %s", (stage, post_id))
    with pytest.raises(psycopg.errors.CheckViolation):
        await conn.execute("UPDATE posts SET stage = 'tweet' WHERE post_id = %s", (post_id,))


async def test_only_an_approval_waits(conn: psycopg.AsyncConnection) -> None:
    post_id = await _post(conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        await conn.execute("UPDATE posts SET state = 'waiting' WHERE post_id = %s", (post_id,))


async def test_a_running_post_holds_a_lease(conn: psycopg.AsyncConnection) -> None:
    post_id = await _post(conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        await conn.execute("UPDATE posts SET state = 'running' WHERE post_id = %s", (post_id,))


@pytest.mark.parametrize(("language", "words"), [("fr", 1500), ("en", 100), ("en", 9000)])
async def test_bad_posts_are_refused(
    conn: psycopg.AsyncConnection, language: str, words: int
) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        await jobs.create(conn, brand="acme", topic="Sattu", language=language, target_words=words)


async def test_a_post_needs_a_known_brand(conn: psycopg.AsyncConnection) -> None:
    with pytest.raises(ValueError, match="no brand 'nope'"):
        await jobs.create(conn, brand="nope", topic="Sattu", language="en", target_words=1500)


async def test_brands_have_unique_simple_slugs(conn: psycopg.AsyncConnection) -> None:
    with pytest.raises(ValueError, match="exists already"):
        await brand.add(conn, "acme", "Acme again")
    with pytest.raises(ValueError, match="lowercase"):
        await brand.add(conn, "Acme Foods", "Acme")
    await _post(conn)
    assert await brand.list_all(conn) == [("acme", "Acme Foods", 1)]
