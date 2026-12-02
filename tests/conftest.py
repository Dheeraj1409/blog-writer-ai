import uuid
from collections.abc import AsyncIterator

import fakes
import psycopg
import pytest
from psycopg import sql

from blogwriter import brand, db
from blogwriter.config import Settings


@pytest.fixture
def anyio_backend() -> str:
    """Async tests run on asyncio only, like the app (anyio's plugin would add trio too)."""
    return "asyncio"


@pytest.fixture(autouse=True)
def _placeholder_images(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test calls a paid image provider, whatever .env says: the environment wins over .env,
    and a test of a provider passes it to Settings, which wins over both."""
    monkeypatch.setenv("IMAGE_PROVIDER", "placeholder")


@pytest.fixture
async def url() -> AsyncIterator[str]:
    """A throwaway database on the project's Postgres (docker compose up -d), dropped after the
    test. Skips the test when Postgres isn't running."""
    admin_url = Settings(gateway_api_key="unused").database_url  # pyright: ignore[reportArgumentType]
    try:
        admin = await psycopg.AsyncConnection.connect(admin_url, autocommit=True)
    except psycopg.OperationalError:
        pytest.skip("Postgres isn't running")
    name = f"blogwriter_test_{uuid.uuid4().hex[:8]}"
    async with admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield psycopg.conninfo.make_conninfo(admin_url, dbname=name)
        finally:
            await admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
async def conn(url: str) -> AsyncIterator[psycopg.AsyncConnection]:
    """A connection to a migrated throwaway database with one brand, `acme`, and its profile."""
    await db.migrate(url)
    async with await db.connect(url) as conn:
        await brand.save(conn, fakes.profile("acme"))
        yield conn


@pytest.fixture
def settings(url: str) -> Settings:
    """Fast settings for the worker: short leases, no back-off, quick polls."""
    return Settings(
        gateway_api_key="unused",  # pyright: ignore[reportArgumentType]
        database_url=url,
        lease_s=0.3,
        retry_backoff_s=0,
        poll_s=0.01,
    )
