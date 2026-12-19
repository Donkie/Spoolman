"""Tests for how a spool's first_used and last_used timestamps are stored.

The columns hold naive UTC, the API writes them out with a Z, and the date filters read a
timestamp that has no UTC offset as UTC. A timestamp written without an offset must therefore be
stored as given, whatever the server's own time zone is, so that the same string finds the spool
again. These tests run with the process time zone set to Europe/Stockholm (UTC+1 in winter, the
zone the integration compose files give the server) to make a local-time reading visible.
"""

import time
from collections.abc import AsyncGenerator, Iterator
from datetime import datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from spoolman.api.v1 import spool as spool_api
from spoolman.database import models, spool
from spoolman.database.database import get_db_session

# What the API receives for "2023-01-01T00:00:00", i.e. midnight UTC by the API's own rule.
NAIVE = datetime.fromisoformat("2023-01-01T00:00:00")
# The same instant as NAIVE, sent with an explicit offset.
AWARE = datetime.fromisoformat("2023-01-01T01:00:00+01:00")


@pytest.fixture(autouse=True)
def server_in_stockholm() -> Iterator[None]:
    """Run each test as if the server's local time zone were Europe/Stockholm."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset() is not available on this platform")
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("TZ", "Europe/Stockholm")
            time.tzset()
            if NAIVE.astimezone().utcoffset() != timedelta(hours=1):
                pytest.skip("the Europe/Stockholm time zone is not installed")
            yield
    finally:
        time.tzset()


@pytest_asyncio.fixture
async def session_maker() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)

    async with AsyncSession(engine) as db:
        db.add(models.Filament(registered=NAIVE, density=1.24, diameter=1.75))
        await db.commit()

    yield async_sessionmaker(engine, expire_on_commit=False)

    await engine.dispose()


async def _stored(session_maker: async_sessionmaker[AsyncSession], spool_id: int) -> models.Spool:
    """Read a spool back in a fresh session, as the next API request would."""
    async with session_maker() as db:
        return await spool.get_by_id(db, spool_id)


@pytest.mark.asyncio
async def test_create_stores_a_timestamp_without_offset_as_given(session_maker: async_sessionmaker[AsyncSession]):
    async with session_maker() as db:
        item = await spool.create(db=db, filament_id=1, first_used=NAIVE, last_used=NAIVE)

    stored = await _stored(session_maker, item.id)
    assert stored.first_used == NAIVE
    assert stored.last_used == NAIVE


@pytest.mark.asyncio
async def test_update_stores_a_timestamp_without_offset_as_given(session_maker: async_sessionmaker[AsyncSession]):
    async with session_maker() as db:
        item = await spool.create(db=db, filament_id=1)
    async with session_maker() as db:
        await spool.update(db=db, spool_id=item.id, data={"first_used": NAIVE, "last_used": NAIVE})

    stored = await _stored(session_maker, item.id)
    assert stored.first_used == NAIVE
    assert stored.last_used == NAIVE


@pytest.mark.asyncio
async def test_a_timestamp_with_offset_is_still_converted_to_utc(session_maker: async_sessionmaker[AsyncSession]):
    async with session_maker() as db:
        created = await spool.create(db=db, filament_id=1, first_used=AWARE)
    async with session_maker() as db:
        await spool.update(db=db, spool_id=created.id, data={"last_used": AWARE})

    stored = await _stored(session_maker, created.id)
    assert stored.first_used == NAIVE
    assert stored.last_used == NAIVE


@pytest.mark.asyncio
async def test_a_timestamp_without_offset_finds_the_spool_it_was_written_to(
    session_maker: async_sessionmaker[AsyncSession],
):
    """End to end over HTTP: the string sent in the body is the string that finds the spool."""

    async def _db_session() -> AsyncGenerator[AsyncSession, None]:
        async with session_maker() as db:
            yield db

    app = FastAPI()
    app.include_router(spool_api.router)
    app.dependency_overrides[get_db_session] = _db_session

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://spoolman") as client:
        created = await client.post("/spool", json={"filament_id": 1, "first_used": "2023-01-01T00:00:00"})
        created.raise_for_status()

        found = await client.get("/spool", params={"first_used": "2023-01-01T00:00:00"})
        found.raise_for_status()
        assert [s["id"] for s in found.json()] == [created.json()["id"]]
        assert created.json()["first_used"] == "2023-01-01T00:00:00Z"
