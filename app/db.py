import os

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def create_database_engine() -> AsyncEngine:
    return create_async_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
