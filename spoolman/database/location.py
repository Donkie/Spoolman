"""Helper functions for the extra fields of locations.

Locations are not rows: a location is the string in `Spool.location`. Its extra field values
are therefore addressed by name.
"""

import sqlalchemy
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from spoolman.database import models
from spoolman.database.extra_field_query import add_where_clause_extra_field
from spoolman.extra_field_registry import EntityType, ExtraFieldType, get_extra_fields


async def get_extra(db: AsyncSession, name: str) -> dict[str, str]:
    """Get the extra field values of a location. Empty if it has none."""
    stmt = select(models.LocationField.key, models.LocationField.value).where(models.LocationField.location == name)
    rows = await db.execute(stmt)
    return dict(rows.tuples().all())


async def update_extra(db: AsyncSession, name: str, extra: dict[str, str | None]) -> None:
    """Merge extra field values into a location, the same way as for the other entities.

    Only the keys present are touched, and a null value removes the location's value.
    """
    await db.execute(
        sqlalchemy.delete(models.LocationField).where(
            models.LocationField.location == name,
            models.LocationField.key.in_(list(extra)),
        ),
    )
    db.add_all(
        [models.LocationField(location=name, key=k, value=v) for k, v in extra.items() if v is not None],
    )
    await db.commit()


async def find_by_extra(db: AsyncSession, extra_field_filters: dict[str, str]) -> list[str]:
    """Find the locations matching all extra field filters.

    Candidates are the locations of spools and those with extra field values, so that an empty
    shelf can be found by its values too.
    """
    candidates = sqlalchemy.union(
        select(models.Spool.location.label("name")).where(models.Spool.location.is_not(None)),
        select(models.LocationField.location.label("name")),
    ).subquery()
    stmt = select(candidates.c.name)

    fields = {field.key: field for field in await get_extra_fields(db, EntityType.location)}
    for field_key, value in extra_field_filters.items():
        field = fields.get(field_key)
        if field is None:
            continue
        stmt = add_where_clause_extra_field(
            stmt=stmt,
            link_column=candidates.c.name,
            id_select=select(models.LocationField.location),
            field_table=models.LocationField,
            field_key=field_key,
            field_type=field.field_type,
            value=value,
            multi_choice=field.multi_choice if field.field_type == ExtraFieldType.choice else None,
        )

    rows = await db.execute(stmt)
    return sorted(row[0] for row in rows.all() if row[0] != "")


async def rename(db: AsyncSession, current_name: str, new_name: str) -> None:
    """Move the extra field values of a location to its new name. Does not commit.

    Renaming onto a location that already has values merges the two; where both have a value
    for a field, the target keeps its own.
    """
    source = await get_extra(db, current_name)
    if not source or current_name == new_name:
        return
    merged = {**source, **await get_extra(db, new_name)}

    # Both names are deleted before inserting: on a case-insensitive database they can be the
    # same rows, when only the case changes.
    await db.execute(
        sqlalchemy.delete(models.LocationField).where(
            models.LocationField.location.in_([current_name, new_name]),
        ),
    )
    db.add_all([models.LocationField(location=new_name, key=k, value=v) for k, v in merged.items()])


async def clear_extra_field(db: AsyncSession, key: str) -> None:
    """Delete all extra fields with a specific key."""
    await db.execute(
        sqlalchemy.delete(models.LocationField).where(models.LocationField.key == key),
    )
    await db.commit()
