"""Helper functions for interacting with filament database objects."""

import logging
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, joinedload

from spoolman.api.v1.models import EventType, Filament, FilamentEvent, MultiColorDirection
from spoolman.database import models, vendor
from spoolman.database.extra_field_query import apply_extra_field_filters_and_sort
from spoolman.database.utils import (
    SortOrder,
    add_where_clause_int_in,
    add_where_clause_int_opt,
    add_where_clause_str,
    add_where_clause_str_opt,
    order_by_clauses,
    parse_nested_field,
)
from spoolman.exceptions import ItemDeleteError, ItemNotFoundError
from spoolman.extra_field_registry import EntityType
from spoolman.math import delta_e, hex_to_rgb, rgb_to_lab
from spoolman.tags import normalize_uid
from spoolman.ws import websocket_manager


async def create(
    *,
    db: AsyncSession,
    density: float,
    diameter: float,
    name: str | None = None,
    vendor_id: int | None = None,
    material: str | None = None,
    price: float | None = None,
    weight: float | None = None,
    spool_weight: float | None = None,
    article_number: str | None = None,
    comment: str | None = None,
    settings_extruder_temp: int | None = None,
    settings_bed_temp: int | None = None,
    color_hex: str | None = None,
    multi_color_hexes: str | None = None,
    multi_color_direction: MultiColorDirection | None = None,
    external_id: str | None = None,
    extra: dict[str, str | None] | None = None,
    commit: bool = True,
) -> models.Filament:
    """Add a new filament to the database.

    commit=False flushes instead of committing and skips the added event, for a caller that
    is batching this write into a larger transaction (see spoolman.database.tag) and will
    commit and notify once, itself, when everything has succeeded.
    """
    vendor_item: models.Vendor | None = None
    if vendor_id is not None:
        vendor_item = await vendor.get_by_id(db, vendor_id)
        # default spool weight from vendor
        if spool_weight is None and vendor_item.empty_spool_weight is not None:
            spool_weight = vendor_item.empty_spool_weight

    filament = models.Filament(
        name=name,
        registered=datetime.utcnow().replace(microsecond=0),
        vendor=vendor_item,
        material=material,
        price=price,
        density=density,
        diameter=diameter,
        weight=weight,
        spool_weight=spool_weight,
        article_number=article_number,
        comment=comment,
        settings_extruder_temp=settings_extruder_temp,
        settings_bed_temp=settings_bed_temp,
        color_hex=color_hex,
        multi_color_hexes=multi_color_hexes,
        multi_color_direction=multi_color_direction.value if multi_color_direction is not None else None,
        external_id=external_id,
        extra=[models.FilamentField(key=k, value=v) for k, v in (extra or {}).items() if v is not None],
        # Explicitly empty, for the reason spoolman.database.spool.create gives: a selectin
        # collection that was never populated is unloaded after the commit, and Filament.from_db
        # would then lazy-load it from async code and raise MissingGreenlet.
        tags=[],
    )
    db.add(filament)
    if not commit:
        await db.flush()
        return filament
    await db.commit()
    await filament_changed(filament, EventType.ADDED)
    return filament


async def get_by_id(db: AsyncSession, filament_id: int) -> models.Filament:
    """Get a filament object from the database by the unique ID."""
    filament = await db.get(
        models.Filament,
        filament_id,
        options=[joinedload("*")],  # Load all nested objects as well
    )
    if filament is None:
        raise ItemNotFoundError(f"No filament with ID {filament_id} found.")
    return filament


async def find(
    *,
    db: AsyncSession,
    ids: list[int] | None = None,
    vendor_name: str | None = None,
    vendor_id: int | Sequence[int] | None = None,
    name: str | None = None,
    material: str | None = None,
    article_number: str | None = None,
    external_id: str | None = None,
    tag: str | None = None,
    extra_field_filters: dict[str, str] | None = None,
    sort_by: dict[str, SortOrder] | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> tuple[list[models.Filament], int]:
    """Find a list of filament objects by search criteria.

    Sort by a field by passing a dict with the field name as key and the sort order as value.
    The field name can contain nested fields, e.g. vendor.name.

    Returns a tuple containing the list of items and the total count of matching items.
    """
    stmt = (
        select(models.Filament)
        .options(contains_eager(models.Filament.vendor))
        .join(models.Filament.vendor, isouter=True)
    )

    stmt = add_where_clause_int_in(stmt, models.Filament.id, ids)
    stmt = add_where_clause_int_opt(stmt, models.Filament.vendor_id, vendor_id)
    stmt = add_where_clause_str(stmt, models.Vendor.name, vendor_name)
    stmt = add_where_clause_str_opt(stmt, models.Filament.name, name)
    stmt = add_where_clause_str_opt(stmt, models.Filament.material, material)
    stmt = add_where_clause_str_opt(stmt, models.Filament.article_number, article_number)
    stmt = add_where_clause_str_opt(stmt, models.Filament.external_id, external_id)
    if tag is not None:
        # The mirror of the spool endpoint's filter: only a tag linked to the filament itself
        # matches, never one on its spools. `uid` is unique, so the join cannot multiply rows,
        # and the count query below shares this statement so it stays in step. normalize_uid
        # raises ValueError on a non-hex UID, which the endpoint turns into a 400.
        stmt = stmt.join(models.Tag, models.Tag.filament_id == models.Filament.id).where(
            models.Tag.uid == normalize_uid(tag),
        )

    total_count = None

    stmt = await apply_extra_field_filters_and_sort(
        db=db,
        stmt=stmt,
        base_obj=models.Filament,
        entity_type=EntityType.filament,
        extra_field_filters=extra_field_filters,
        sort_by=sort_by,
    )

    if sort_by is not None:
        for fieldstr, order in sort_by.items():
            # Check if this is a custom field sort
            if fieldstr.startswith("extra."):
                continue

            field = parse_nested_field(models.Filament, fieldstr)
            stmt = stmt.order_by(*order_by_clauses([field], order))

    # Break ties on the primary key. Without a total order the database may arrange tied rows
    # differently for each page, so a page repeats one row and another is never returned.
    if sort_by is None or "id" not in sort_by:
        stmt = stmt.order_by(models.Filament.id.asc())

    if limit is not None:
        total_count_stmt = stmt.with_only_columns(func.count(), maintain_column_froms=True).order_by(None)
        total_count = (await db.execute(total_count_stmt)).scalar()
        stmt = stmt.offset(offset).limit(limit)

    rows = await db.execute(
        stmt,
        execution_options={"populate_existing": True},
    )
    result = list(rows.unique().scalars().all())
    if total_count is None:
        total_count = len(result)

    return result, total_count


async def update(
    *,
    db: AsyncSession,
    filament_id: int,
    data: dict,
) -> models.Filament:
    """Update the fields of a filament object."""
    filament = await get_by_id(db, filament_id)
    for k, v in data.items():
        if k == "vendor_id":
            if v is None:
                filament.vendor = None
            else:
                filament.vendor = await vendor.get_by_id(db, v)
        elif k == "extra":
            # Merged per key, the same as a spool's and a vendor's: only the keys present in
            # the patch are touched, and a null value means the filament has no value for
            # that field, so its row is dropped and not re-added — that is how a value that
            # has been set gets cleared.
            filament.extra = [f for f in filament.extra if f.key not in v]
            filament.extra.extend([models.FilamentField(key=k, value=v) for k, v in v.items() if v is not None])
        elif k == "multi_color_direction":
            filament.multi_color_direction = v.value if v is not None else None
        else:
            setattr(filament, k, v)
    await db.commit()
    # A spool's response embeds its filament and carries values derived from it
    # (remaining_length, and the initial_weight/price fall-backs), so this edit changed
    # every one of this filament's spool payloads without touching a spool row.
    # We deliberately do NOT re-broadcast those spools: a filament shared by hundreds of
    # spools would turn one PATCH into hundreds of ORM loads and websocket frames inside
    # the request. Subscribers are expected to treat a filament event as invalidating the
    # spools that reference it and refetch what they still have on screen — see
    # client_v2/src/lib/stores/inventory.svelte.ts. The same reasoning applies to vendor
    # updates, which is why there is no vendor-side fan-out either.
    #
    # Note for anyone tempted to re-add it: remaining_length (the field that prompted the
    # original fan-out) is derived from density and diameter, so a client that renders it
    # from the filament it already holds — as client_v2 does — recomputes it from the
    # filament event alone. A client that instead caches the server's computed value does
    # need to refetch. Either way that is the subscriber's job, not a fan-out here.
    await filament_changed(filament, EventType.UPDATED)
    return filament


async def delete(db: AsyncSession, filament_id: int) -> None:
    """Delete a filament object."""
    filament = await get_by_id(db, filament_id)
    await db.delete(filament)
    try:
        await db.commit()  # Flush immediately so any errors are propagated in this request.
        await filament_changed(filament, EventType.DELETED)
    except IntegrityError as exc:
        await db.rollback()
        raise ItemDeleteError("Failed to delete filament.") from exc


async def clear_extra_field(db: AsyncSession, key: str) -> None:
    """Delete all extra fields with a specific key."""
    await db.execute(
        sqlalchemy.delete(models.FilamentField).where(models.FilamentField.key == key),
    )
    await db.commit()


logger = logging.getLogger(__name__)


async def find_materials(
    *,
    db: AsyncSession,
) -> list[str]:
    """Find a list of filament materials by searching for distinct values in the filament table."""
    stmt = select(models.Filament.material).distinct()
    rows = await db.execute(stmt)
    return [row[0] for row in rows.all() if row[0] is not None]


async def find_article_numbers(
    *,
    db: AsyncSession,
) -> list[str]:
    """Find a list of filament article numbers by searching for distinct values in the filament table."""
    stmt = select(models.Filament.article_number).distinct()
    rows = await db.execute(stmt)
    return [row[0] for row in rows.all() if row[0] is not None]


async def find_by_color(
    *,
    db: AsyncSession,
    color_query_hex: str,
    similarity_threshold: float = 25,
) -> list[int]:
    """Find the ids of filaments whose color is similar to the given color.

    Only the id and color columns are read from the database, so the whole catalog can be scanned
    cheaply without instantiating full ORM objects (or their vendor joins); callers load the full
    rows for just the matched ids. Multi-color filaments match if any of their colors is similar.

    The similarity threshold is a value between 0 and 100, where 0 means the colors must be identical and 100 means
    pretty much all colors are considered similar.
    """
    color_query_lab = rgb_to_lab(hex_to_rgb(color_query_hex))

    stmt = select(
        models.Filament.id,
        models.Filament.color_hex,
        models.Filament.multi_color_hexes,
    )
    rows = (await db.execute(stmt)).all()

    matched_ids: list[int] = []
    for filament_id, color_hex, multi_color_hexes in rows:
        if color_hex is not None:
            colors = [color_hex]
        elif multi_color_hexes is not None:
            colors = multi_color_hexes.split(",")
        else:
            continue

        for color in colors:
            color_lab = rgb_to_lab(hex_to_rgb(color))
            if delta_e(color_query_lab, color_lab) <= similarity_threshold:
                matched_ids.append(filament_id)
                break

    return matched_ids


async def filament_changed(filament: models.Filament, typ: EventType) -> None:
    """Notify websocket clients that a filament has changed."""
    try:
        await websocket_manager.send(
            ("filament", str(filament.id)),
            FilamentEvent(
                type=typ,
                resource="filament",
                date=datetime.utcnow(),
                payload=Filament.from_db(filament),
            ),
        )
    except Exception:
        # Important to have a catch-all here since we don't want to stop the call if this fails.
        logger.exception("Failed to send websocket message")
