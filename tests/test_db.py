"""The schema against a real Postgres: migrations apply once, and the constraints hold."""

import psycopg
import pytest

from blogwriter import brand, db, jobs

pytestmark = pytest.mark.anyio


async def test_migrations_apply_once(url: str) -> None:
    assert await db.migrate(url) == [
        "0001_init.sql",
        "0002_brand_profiles.sql",
        "0003_web.sql",
        "0004_headings.sql",
        "0005_evals.sql",
        "0006_images.sql",
        "0007_review.sql",
        "0008_production.sql",
    ]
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


async def test_a_post_needs_a_brand_with_a_profile(conn: psycopg.AsyncConnection) -> None:
    with pytest.raises(ValueError, match="no brand 'nope'"):
        await jobs.create(conn, brand="nope", topic="Sattu", language="en", target_words=1500)
    await conn.execute("INSERT INTO brands (slug, name) VALUES ('bare', 'Bare')")
    with pytest.raises(ValueError, match="has no profile"):
        await jobs.create(conn, brand="bare", topic="Sattu", language="en", target_words=1500)


async def test_brand_slugs_are_simple(conn: psycopg.AsyncConnection) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        await conn.execute("INSERT INTO brands (slug, name) VALUES ('Acme Foods', 'Acme')")
    await _post(conn)
    assert await brand.list_all(conn) == [("acme", "Acme Foods", 1, 1, False)]


async def test_a_wordpress_login_is_all_or_nothing(conn: psycopg.AsyncConnection) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        await conn.execute("UPDATE brands SET wp_url = 'https://acme.test' WHERE slug = 'acme'")
