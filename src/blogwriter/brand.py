"""Brands: the sites posts are written for. The profile (voice, approved claims, image style,
WordPress login) comes with brand setup (Topic 2)."""

import psycopg


async def add(conn: psycopg.AsyncConnection, slug: str, name: str) -> int:
    try:
        cur = await conn.execute(
            "INSERT INTO brands (slug, name) VALUES (%s, %s) RETURNING brand_id", (slug, name)
        )
    except psycopg.errors.UniqueViolation:
        raise ValueError(f"brand {slug!r} exists already") from None
    except psycopg.errors.CheckViolation:
        raise ValueError(
            f"bad brand: the slug ({slug!r}) takes lowercase letters, digits and dashes,"
            " and the name can't be empty"
        ) from None
    row = await cur.fetchone()
    assert row is not None
    return row[0]


async def list_all(conn: psycopg.AsyncConnection) -> list[tuple[str, str, int]]:
    """(slug, name, posts) per brand."""
    cur = await conn.execute(
        "SELECT b.slug, b.name, count(p.post_id) FROM brands b"
        " LEFT JOIN posts p USING (brand_id) GROUP BY b.brand_id ORDER BY b.slug"
    )
    return await cur.fetchall()
