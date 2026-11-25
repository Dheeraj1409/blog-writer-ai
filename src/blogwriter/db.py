"""Postgres: connections, and the schema migrations (plain SQL files in migrations/, applied in
name order, each once)."""

from importlib.resources import files
from importlib.resources.abc import Traversable

import psycopg

MIGRATIONS = files("blogwriter") / "migrations"


async def connect(url: str) -> psycopg.AsyncConnection:
    """Autocommit: a write that spans statements opens `conn.transaction()` itself."""
    return await psycopg.AsyncConnection.connect(url, autocommit=True)


async def pending(conn: psycopg.AsyncConnection) -> list[Traversable]:
    cur = await conn.execute("SELECT to_regclass('schema_migrations') IS NOT NULL")
    row = await cur.fetchone()
    applied: set[str] = set()
    if row and row[0]:
        cur = await conn.execute("SELECT name FROM schema_migrations")
        applied = {name for (name,) in await cur.fetchall()}
    todo = [f for f in MIGRATIONS.iterdir() if f.name.endswith(".sql") and f.name not in applied]
    return sorted(todo, key=lambda f: f.name)


async def migrate(url: str) -> list[str]:
    """Applies the pending migrations, each in its own transaction, and returns their names."""
    async with await connect(url) as conn:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations"
            " (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        todo = await pending(conn)
        for migration in todo:
            async with conn.transaction():
                await conn.execute(migration.read_text())  # pyright: ignore[reportArgumentType]
                await conn.execute(
                    "INSERT INTO schema_migrations (name) VALUES (%s)", (migration.name,)
                )
    return [m.name for m in todo]
