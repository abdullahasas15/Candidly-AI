import os
from contextlib import asynccontextmanager
from sqlalchemy import text
from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base

from dotenv import load_dotenv

load_dotenv()
DATABASE_URL = os.environ["DATABASE_URL"]

engine = create_async_engine(
    DATABASE_URL,
    echo=False,
    future=True,
    pool_size=10,
    max_overflow=20,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

Base = declarative_base()

async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()

# A live interview owns one dedicated connection. Closing that connection also
# releases the lock after a worker crash, without exhausting the request pool.
_ownership_engine = create_async_engine(DATABASE_URL, poolclass=NullPool)


async def try_transaction_lock(connection, resource: str) -> bool:
    return bool(await connection.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:resource, 0))"),
        {"resource": resource},
    ))


@asynccontextmanager
async def resource_lease(resource: str):
    async with _ownership_engine.begin() as connection:
        yield await try_transaction_lock(connection, resource)
