import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine


def create_database_engine() -> AsyncEngine:
    return create_async_engine(
        os.environ["DATABASE_URL"], pool_pre_ping=True, hide_parameters=True
    )


def psycopg_conninfo() -> str:
    url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


@asynccontextmanager
async def database_connection(
    *, commit: bool = False, engine: AsyncEngine | None = None
) -> AsyncIterator[AsyncConnection]:
    owned_engine = create_database_engine() if engine is None else None
    target_engine = engine or owned_engine
    assert target_engine is not None
    try:
        async with target_engine.begin() if commit else target_engine.connect() as connection:
            yield connection
    finally:
        if owned_engine is not None:
            await owned_engine.dispose()
