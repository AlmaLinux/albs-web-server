import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

import alws.app  # noqa: F401, sets the statement_timeout of new connections
from alws.config import settings

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("timeout, expected", [(7, "7s"), (0, "0")])
async def test_api_db_statement_timeout(monkeypatch, timeout, expected):
    """
    The connections of the web API process, through asyncpg (the ALBS and
    the async Pulp session) and psycopg2 (the sync Pulp session) alike, get
    the configured statement_timeout.
    """
    monkeypatch.setattr(settings, "api_db_statement_timeout", timeout)

    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text("SHOW statement_timeout"))
            assert result.scalar() == expected
    finally:
        await engine.dispose()

    sync_engine = create_engine(settings.sync_database_url, poolclass=NullPool)
    try:
        with sync_engine.connect() as connection:
            result = connection.execute(text("SHOW statement_timeout"))
            assert result.scalar() == expected
    finally:
        sync_engine.dispose()
