"""Tests for what filament.get_by_id and spool.get_by_id load.

Everything a caller touches has to be loaded up front: reading an unloaded relationship from async
code raises MissingGreenlet. These tests need a real session for that to mean anything, so, like
test_tag_autocreate.py, this file builds its own throwaway in-memory SQLite engine. Each step runs
in a new session, as each request does, so nothing is served from an earlier step's identity map.
"""

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from spoolman.api.v1.models import Filament, Spool
from spoolman.database import filament, models, spool, tag, vendor
from spoolman.exceptions import ItemDeleteError

SessionMaker = async_sessionmaker[AsyncSession]

SPOOL_COUNT = 5
VENDOR_EXTRA = {f"v{i}": f'"vendor {i}"' for i in range(3)}
FILAMENT_EXTRA = {f"f{i}": f'"filament {i}"' for i in range(3)}
SPOOL_EXTRA = {f"s{i}": f'"spool {i}"' for i in range(3)}


@pytest_asyncio.fixture
async def session_maker() -> AsyncGenerator[SessionMaker, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)
    yield async_sessionmaker(engine, autocommit=False, autoflush=True, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def ids(session_maker: SessionMaker) -> tuple[int, list[int]]:
    """Create a filament with several spools, and extra fields and tags on every level."""
    async with session_maker() as db:
        vendor_item = await vendor.create(db=db, name="Vendor", extra=VENDOR_EXTRA)
        filament_item = await filament.create(
            db=db,
            name="Filament",
            density=1.24,
            diameter=1.75,
            weight=1000,
            vendor_id=vendor_item.id,
            extra=FILAMENT_EXTRA,
        )
        filament_id = filament_item.id
    spool_ids = []
    for _ in range(SPOOL_COUNT):
        async with session_maker() as db:
            spool_ids.append((await spool.create(db=db, filament_id=filament_id, extra=SPOOL_EXTRA)).id)
    async with session_maker() as db:
        await tag.link_filament(db=db, filament_id=filament_id, uid="04A2B3C4D5E601")
    async with session_maker() as db:
        await tag.link_spool(db=db, spool_id=spool_ids[0], uid="04A2B3C4D5E602")
    return filament_id, spool_ids


def _assert_filament(result: Filament) -> None:
    assert result.name == "Filament"
    assert result.extra == FILAMENT_EXTRA
    assert [t.uid for t in result.tags] == ["04A2B3C4D5E601"]
    assert result.vendor is not None
    assert result.vendor.name == "Vendor"
    assert result.vendor.extra == VENDOR_EXTRA


@pytest.mark.asyncio
async def test_filament_is_loaded_completely(session_maker: SessionMaker, ids: tuple[int, list[int]]):
    async with session_maker() as db:
        item = await filament.get_by_id(db, ids[0])
        _assert_filament(Filament.from_db(item))


@pytest.mark.asyncio
async def test_loading_a_filament_does_not_load_its_spools(session_maker: SessionMaker, ids: tuple[int, list[int]]):
    async with session_maker() as db:
        item = await filament.get_by_id(db, ids[0])
        assert "spools" in sqlalchemy.inspect(item).unloaded


@pytest.mark.asyncio
async def test_spool_is_loaded_completely(session_maker: SessionMaker, ids: tuple[int, list[int]]):
    async with session_maker() as db:
        result = Spool.from_db(await spool.get_by_id(db, ids[1][0]))
    assert result.extra == SPOOL_EXTRA
    assert [t.uid for t in result.tags] == ["04A2B3C4D5E602"]
    _assert_filament(result.filament)


@pytest.mark.asyncio
async def test_moving_a_spool_to_another_filament(session_maker: SessionMaker, ids: tuple[int, list[int]]):
    filament_id, spool_ids = ids
    async with session_maker() as db:
        other_id = (await filament.create(db=db, name="Other", density=1.24, diameter=1.75)).id
    async with session_maker() as db:
        moved = await spool.update(db=db, spool_id=spool_ids[0], data={"filament_id": other_id})
        assert Spool.from_db(moved).filament.name == "Other"
    async with session_maker() as db:
        assert (await spool.find(db=db, filament_id=filament_id))[1] == SPOOL_COUNT - 1
        assert (await spool.find(db=db, filament_id=other_id))[1] == 1


@pytest.mark.asyncio
async def test_a_filament_can_only_be_deleted_once_it_has_no_spools(
    session_maker: SessionMaker,
    ids: tuple[int, list[int]],
):
    filament_id, spool_ids = ids
    async with session_maker() as db:
        with pytest.raises(ItemDeleteError):
            await filament.delete(db, filament_id)
    async with session_maker() as db:
        assert (await spool.find(db=db, filament_id=filament_id))[1] == SPOOL_COUNT

    for spool_id in spool_ids:
        async with session_maker() as db:
            await spool.delete(db, spool_id)
    async with session_maker() as db:
        await filament.delete(db, filament_id)

    async with session_maker() as db:
        for table in (models.Filament, models.FilamentField, models.Spool, models.SpoolField, models.Tag):
            assert await db.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(table)) == 0
