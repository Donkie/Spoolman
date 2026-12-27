"""Helper functions for interacting with spool database objects."""

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import sqlalchemy
from sqlalchemy import ColumnElement, case, func
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, joinedload
from sqlalchemy.sql.functions import coalesce

from spoolman.api.v1.models import (
    EventType,
    Spool,
    SpoolEvent,
    SpoolGroupPreviewFilament,
    SpoolGroupPreviewSpool,
    _sanitize_color_hex,
    _sanitize_multi_color_hexes,
)
from spoolman.database import filament, models
from spoolman.database.extra_field_query import (
    ExtraFieldJoin,
    apply_extra_field_filters_and_sort,
    apply_spool_related_extra_filters,
    extra_field_join,
    extra_field_sort_expr,
    extra_field_value_text,
)
from spoolman.database.utils import (
    SortOrder,
    add_where_clause_datetime_opt,
    add_where_clause_int,
    add_where_clause_int_opt,
    add_where_clause_str,
    add_where_clause_str_opt,
    case_insensitive_sort_expr,
    order_by_clauses,
    parse_nested_field,
)
from spoolman.exceptions import ItemCreateError, ItemNotFoundError, SpoolMeasureError
from spoolman.extra_field_registry import EntityType, ExtraField, ExtraFieldType, get_extra_fields
from spoolman.math import weight_from_length
from spoolman.tags import normalize_uid
from spoolman.ws import websocket_manager

logger = logging.getLogger(__name__)


def utc_timezone_naive(dt: datetime) -> datetime:
    """Convert a datetime object to UTC and remove timezone info."""
    return dt.astimezone(tz=timezone.utc).replace(tzinfo=None)


async def create(
    *,
    db: AsyncSession,
    filament_id: int,
    remaining_weight: float | None = None,
    initial_weight: float | None = None,
    spool_weight: float | None = None,
    used_weight: float | None = None,
    first_used: datetime | None = None,
    last_used: datetime | None = None,
    price: float | None = None,
    location: str | None = None,
    lot_nr: str | None = None,
    comment: str | None = None,
    archived: bool = False,
    extra: dict[str, str | None] | None = None,
    commit: bool = True,
) -> models.Spool:
    """Add a new spool to the database. Leave weight empty to assume full spool.

    commit=False flushes instead of committing and skips the added event, for a caller that
    is batching this write into a larger transaction (see spoolman.database.tag) and will
    commit and notify once, itself, when everything has succeeded.
    """
    filament_item = await filament.get_by_id(db, filament_id)

    # Set spool_weight to spool_weight if spool_weight is not null and spool_weight not provided
    if spool_weight is None and filament_item.spool_weight is not None:
        spool_weight = filament_item.spool_weight

    # Calculate initial_weight if not provided
    if initial_weight is None and filament_item.weight is not None:
        initial_weight = filament_item.weight

    if used_weight is None:
        if remaining_weight is not None:
            if initial_weight is None or initial_weight == 0:
                raise ItemCreateError(
                    "remaining_weight can only be used if the initial_weight is "
                    "defined or the filament has a weight set.",
                )
            used_weight = max(initial_weight - remaining_weight, 0)
        else:
            used_weight = 0

    # Convert datetime values to UTC and remove timezone info
    if first_used is not None:
        first_used = utc_timezone_naive(first_used)
    if last_used is not None:
        last_used = utc_timezone_naive(last_used)

    spool = models.Spool(
        filament=filament_item,
        registered=datetime.utcnow().replace(microsecond=0),
        initial_weight=initial_weight,
        spool_weight=spool_weight,
        used_weight=used_weight,
        price=price,
        first_used=first_used,
        last_used=last_used,
        location=location,
        lot_nr=lot_nr,
        comment=comment,
        archived=archived,
        extra=[models.SpoolField(key=k, value=v) for k, v in (extra or {}).items() if v is not None],
        # Explicitly empty rather than left unset: a selectin collection that was never
        # populated is *unloaded* on the persistent object after the commit below, so
        # Spool.from_db would emit a lazy SELECT from async code and raise MissingGreenlet.
        # A new spool has no tags, and saying so costs nothing.
        tags=[],
    )
    db.add(spool)
    if not commit:
        await db.flush()
        return spool
    await db.commit()
    await spool_changed(spool, EventType.ADDED)
    return spool


async def get_by_id(db: AsyncSession, spool_id: int) -> models.Spool:
    """Get a spool object from the database by the unique ID."""
    spool = await db.get(
        models.Spool,
        spool_id,
        options=[joinedload("*")],  # Load all nested objects as well
    )
    if spool is None:
        raise ItemNotFoundError(f"No spool with ID {spool_id} found.")
    return spool


async def find(  # noqa: C901
    *,
    db: AsyncSession,
    filament_name: str | None = None,
    filament_id: int | Sequence[int] | None = None,
    filament_material: str | None = None,
    filament_multi_color_direction: str | None = None,
    vendor_name: str | None = None,
    vendor_id: int | Sequence[int] | None = None,
    location: str | None = None,
    lot_nr: str | None = None,
    tag: str | None = None,
    allow_archived: bool = False,
    first_used: str | None = None,
    last_used: str | None = None,
    registered: str | None = None,
    extra_field_filters: dict[str, str] | None = None,
    filament_extra_field_filters: dict[str, str] | None = None,
    vendor_extra_field_filters: dict[str, str] | None = None,
    sort_by: dict[str, SortOrder] | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> tuple[list[models.Spool], int]:
    """Find a list of spool objects by search criteria.

    Sort by a field by passing a dict with the field name as key and the sort order as value.
    The field name can contain nested fields, e.g. filament.name.

    Returns a tuple containing the list of items and the total count of matching items.
    """
    stmt = _apply_spool_filters(
        sqlalchemy.select(models.Spool),
        filament_name=filament_name,
        filament_id=filament_id,
        filament_material=filament_material,
        filament_multi_color_direction=filament_multi_color_direction,
        vendor_name=vendor_name,
        vendor_id=vendor_id,
        location=location,
        lot_nr=lot_nr,
        tag=tag,
        allow_archived=allow_archived,
        first_used=first_used,
        last_used=last_used,
        registered=registered,
    ).options(contains_eager(models.Spool.filament).contains_eager(models.Filament.vendor))

    total_count = None

    stmt = await apply_extra_field_filters_and_sort(
        db=db,
        stmt=stmt,
        base_obj=models.Spool,
        entity_type=EntityType.spool,
        extra_field_filters=extra_field_filters,
        sort_by=sort_by,
    )
    stmt = await apply_spool_related_extra_filters(
        db=db,
        stmt=stmt,
        filament_filters=filament_extra_field_filters,
        vendor_filters=vendor_extra_field_filters,
    )

    if sort_by is not None:
        for fieldstr, order in sort_by.items():
            # Check if this is a custom field sort
            if fieldstr.startswith("extra."):
                continue

            sorts = []
            if fieldstr == "remaining_weight":
                sorts.append(
                    coalesce(models.Spool.initial_weight, models.Filament.weight) - models.Spool.used_weight,
                )
            elif fieldstr == "remaining_length":
                # Simplified weight -> length formula. Absolute value is not correct but the proportionality
                # is still kept, which means the sort order is correct.
                sorts.append(
                    (coalesce(models.Spool.initial_weight, models.Filament.weight) - models.Spool.used_weight)
                    / models.Filament.density
                    / (models.Filament.diameter * models.Filament.diameter),
                )
            elif fieldstr == "used_length":
                sorts.append(
                    models.Spool.used_weight
                    / models.Filament.density
                    / (models.Filament.diameter * models.Filament.diameter),
                )
            elif fieldstr == "filament.combined_name":
                sorts.append(case_insensitive_sort_expr(models.Vendor.name))
                sorts.append(case_insensitive_sort_expr(models.Filament.name))
            elif fieldstr == "filament.vendor.name":
                sorts.append(case_insensitive_sort_expr(models.Vendor.name))
            elif fieldstr == "price":
                sorts.append(coalesce(models.Spool.price, models.Filament.price))
            else:
                sorts.append(case_insensitive_sort_expr(parse_nested_field(models.Spool, fieldstr)))

            stmt = stmt.order_by(*order_by_clauses(sorts, order))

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


GROUP_BY_COLUMNS = {
    "filament": models.Spool.filament_id,
    "vendor": models.Filament.vendor_id,
    "material": models.Filament.material,
    "location": models.Spool.location,
}

# The two axes keyed by an entity id rather than by a value, and the column that names each
# group. The rest are their own title.
ENTITY_GROUP_BY_TITLES = {
    "filament": models.Filament.name,
    "vendor": models.Vendor.name,
}

# The group key and title of the two axes include_empty can list, which select FROM the entity
# itself (see _entities_with_their_spools_stmt) rather than reading it off the spools.
EMPTY_GROUP_COLUMNS = {
    "filament": (models.Filament.id, models.Filament.name),
    "vendor": (models.Vendor.id, models.Vendor.name),
}

# Prefix marking a reference to one of the spool's extra fields rather than a built-in column.
EXTRA_FIELD_PREFIX = "extra."

# Mirrors the Spool.location column width, so an over-long rename is a 400 and not a 500.
LOCATION_MAX_LENGTH = 64

# Extra fields whose value is a single plain string, and which can therefore be grouped on and
# renamed by value. Multi-choice is excluded because its value is a JSON *array*: two spools
# with overlapping-but-unequal selections are neither the same value nor cleanly different
# ones, and there is no single value to match or write.
SINGLE_VALUE_EXTRA_FIELD_TYPES = (ExtraFieldType.text, ExtraFieldType.choice)


def _not_archived() -> ColumnElement:
    """Match spools that are not archived.

    `archived` is nullable with a default of false, so "not archived" has to mean false OR null.
    Shared because this condition lands in two different places: a WHERE for the spool queries,
    and a JOIN condition for the one that lists filaments (see find_groups' include_empty).
    """
    return sqlalchemy.or_(
        models.Spool.archived.is_(False),
        models.Spool.archived.is_(None),
    )


def _apply_filament_filters(
    stmt: sqlalchemy.Select,
    *,
    filament_id_column: ColumnElement,
    vendor_id_column: ColumnElement = models.Filament.vendor_id,
    filament_name: str | None = None,
    filament_id: int | Sequence[int] | None = None,
    filament_material: str | None = None,
    filament_multi_color_direction: str | None = None,
    vendor_name: str | None = None,
    vendor_id: int | Sequence[int] | None = None,
) -> sqlalchemy.Select:
    """Apply the filters that describe the FILAMENT, whatever the query is selecting.

    Split out from the spool filters below because these are the ones a filament can answer on
    its own, with no spool involved -- which is exactly what the query behind include_empty needs
    (see find_groups). `filament_id_column` names whichever column holds the filament's id in the
    query at hand: Spool.filament_id when selecting spools, Filament.id when selecting filaments.
    `vendor_id_column` likewise: the vendor-listing query selects FROM Vendor, where a vendor with
    no filaments has a NULL Filament.vendor_id, so a `vendor.id` filter must test Vendor.id there
    or it would silently drop the very manufacturers that mode exists to list.

    Assumes Filament and Vendor are already joined.
    """
    stmt = add_where_clause_int(stmt, filament_id_column, filament_id)
    stmt = add_where_clause_int_opt(stmt, vendor_id_column, vendor_id)
    stmt = add_where_clause_str(stmt, models.Vendor.name, vendor_name)
    stmt = add_where_clause_str_opt(stmt, models.Filament.name, filament_name)
    stmt = add_where_clause_str_opt(stmt, models.Filament.material, filament_material)
    return add_where_clause_str_opt(stmt, models.Filament.multi_color_direction, filament_multi_color_direction)


def _apply_spool_filters(
    stmt: sqlalchemy.Select,
    *,
    filament_name: str | None = None,
    filament_id: int | Sequence[int] | None = None,
    filament_material: str | None = None,
    filament_multi_color_direction: str | None = None,
    vendor_name: str | None = None,
    vendor_id: int | Sequence[int] | None = None,
    location: str | None = None,
    lot_nr: str | None = None,
    tag: str | None = None,
    allow_archived: bool = False,
    first_used: str | None = None,
    last_used: str | None = None,
    registered: str | None = None,
) -> sqlalchemy.Select:
    """Apply the standard spool joins and where-clauses shared by find and find_groups."""
    stmt = stmt.join(models.Spool.filament, isouter=True).join(models.Filament.vendor, isouter=True)
    if tag is not None:
        # Spool-scoped, so it lives here and not in _apply_filament_filters: this finds the spool
        # a tag is linked to, never the spools of a filament a tag is linked to. A filament's own
        # tags are looked up on the filament endpoint. That is also why no tag filter can reach
        # the include_empty query, which lists filaments and never calls this builder (see
        # find_groups); the group endpoint takes no `tag` for the same reason.
        #
        # An inner join rather than a subquery, so the list query and the count query stay
        # in sync automatically: they share this builder. `uid` is unique, so at most one
        # tag row can match and the join cannot multiply result rows -- which is why the
        # contains_eager chain for filament/vendor is unaffected.
        #
        # The join condition also does the filtering: a tag that points at something other
        # than a spool has a null `spool_id`, which matches no spool, so such a UID finds
        # nothing here rather than finding the wrong thing.
        stmt = stmt.join(models.Tag, models.Tag.spool_id == models.Spool.id).where(
            models.Tag.uid == normalize_uid(tag),
        )
    stmt = _apply_filament_filters(
        stmt,
        filament_id_column=models.Spool.filament_id,
        filament_name=filament_name,
        filament_id=filament_id,
        filament_material=filament_material,
        filament_multi_color_direction=filament_multi_color_direction,
        vendor_name=vendor_name,
        vendor_id=vendor_id,
    )
    stmt = add_where_clause_str_opt(stmt, models.Spool.location, location)
    stmt = add_where_clause_str_opt(stmt, models.Spool.lot_nr, lot_nr)
    stmt = add_where_clause_datetime_opt(stmt, models.Spool.first_used, first_used)
    stmt = add_where_clause_datetime_opt(stmt, models.Spool.last_used, last_used)
    stmt = add_where_clause_datetime_opt(stmt, models.Spool.registered, registered)
    if not allow_archived:
        stmt = stmt.where(_not_archived())
    return stmt


def _blank_as_null(col: ColumnElement) -> ColumnElement:
    """Fold an empty string into NULL, so a value-keyed axis has ONE "no value" group.

    A spool with no value for a string field can spell that as NULL or as an empty string, and
    the two are distinct to the database — left alone they become two groups the client can only
    render as the same "unassigned" one. Filtering already treats both as unset (see
    add_where_clause_str_opt and the empty branch of add_where_clause_extra_field), so grouping
    has to agree or a group's count will not match the spools that group's filter returns.
    """
    return func.nullif(col, "")


async def _resolve_group_by(
    db: AsyncSession,
    group_by: str,
) -> tuple[ColumnElement, ColumnElement, ExtraFieldJoin | None]:
    """Resolve a group_by into the column to group on, the column to title groups by, and any join.

    Grouping is either on a built-in column or on one of the spool's extra fields. The latter
    lives in its own table, so it comes with a join the caller has to apply once the SELECT exists.
    """
    if group_by.startswith(EXTRA_FIELD_PREFIX):
        field_key = _extra_field_key(await get_extra_fields(db, EntityType.spool), group_by)
        join = extra_field_join(EntityType.spool, field_key)
        # The value is the group's title as well; there is no separate entity to name it.
        col = _blank_as_null(join.value)
        return col, col, join
    if group_by in ENTITY_GROUP_BY_TITLES:
        # Keyed by entity id, which has no blank spelling; the entity names the group.
        return GROUP_BY_COLUMNS[group_by], ENTITY_GROUP_BY_TITLES[group_by], None
    if group_by in GROUP_BY_COLUMNS:
        # material/location: the value is the group's title, and a blank one is no value.
        col = _blank_as_null(GROUP_BY_COLUMNS[group_by])
        return col, col, None
    raise ValueError(
        f"Invalid group_by field '{group_by}'. Must be one of {sorted(GROUP_BY_COLUMNS)} "
        f"or '{EXTRA_FIELD_PREFIX}<spool extra field key>'.",
    )


def _extra_field_key(spool_fields: Sequence[ExtraField], reference: str) -> str:
    """Resolve an `extra.<key>` reference to its bare key, rejecting fields that can't carry one.

    Shared by grouping and by renaming a value, which need the same guarantee: the field exists,
    and one spool has exactly one plain string in it.
    """
    field_key = reference[len(EXTRA_FIELD_PREFIX) :]
    field = next((f for f in spool_fields if f.key == field_key), None)
    if field is None:
        raise ValueError(f"Unknown spool extra field '{field_key}'.")
    is_multi_choice = field.field_type == ExtraFieldType.choice and field.multi_choice
    if field.field_type not in SINGLE_VALUE_EXTRA_FIELD_TYPES or is_multi_choice:
        raise ValueError(
            f"Spool extra field '{field_key}' does not hold a single plain value. "
            f"Only text and single-choice fields do.",
        )
    return field_key


@dataclass
class SpoolGroupResult:
    """One aggregated spool group, with the grouped entity hydrated for its header."""

    key: object
    spool_count: int
    in_use_count: int
    total_remaining_weight: float
    last_used: datetime | None
    filament: models.Filament | None
    vendor: models.Vendor | None
    # Only for group_by=vendor: the number of distinct filaments behind the group.
    filament_count: int | None = None
    # Only with `preview` (see find_groups): a few of the group's members, for the list to draw.
    spools: list[SpoolGroupPreviewSpool] | None = None
    filaments: list[SpoolGroupPreviewFilament] | None = None
    # Only for page_by=spools: the slice of this group's spools that belongs to the returned page.
    page_spool_offset: int | None = None
    page_spool_count: int | None = None


def _axis_columns(group_by: str) -> tuple[ColumnElement, ...]:
    """Extra columns only some axes select, so every other axis' SQL stays exactly as it was."""
    if group_by == "vendor":
        return (func.count(sqlalchemy.distinct(models.Filament.id)).label("filament_count"),)
    return ()


@dataclass
class SpoolGroupsPage:
    """One page of groups plus the totals over ALL matching groups (before pagination)."""

    groups: list[SpoolGroupResult]
    total_count: int
    # Total units paginated over: matching groups for page_by=groups, or total page units
    # (spools plus one per empty group) for page_by=spools.
    total_page_units: int
    # Sums of the per-group aggregates across every matching group, not just this page, so a list
    # can show "N spools, X g" for the whole result without fetching it.
    total_spools: int
    total_remaining_weight: float


# How many members a group's `preview` carries. The list draws a row of pips / swatches per group,
# and a few are enough to recognise the group by; the full set is one spool/filament search away.
# Capped here (in Python, after one query) rather than in SQL, which would need a window function.
PREVIEW_SPOOL_LIMIT = 5
PREVIEW_FILAMENT_LIMIT = 4


def _group_aggregates() -> tuple[ColumnElement, ColumnElement, ColumnElement, ColumnElement]:
    """Build the four per-group aggregates as SQL expressions.

    Each one is written to come out right for a group with NO spools in it, which is what the
    include_empty query below produces: COUNT over a column is 0 rather than NULL when there is
    nothing to count, and the one SUM is folded to zero explicitly. That keeps a single set of
    formulas for both group queries -- an empty group's numbers can never drift from a populated
    one's, because they are the same SQL.
    """
    # Remaining weight is computed (see Spool.from_db); mirror that formula so the sum is correct.
    # The fallback literal is 0.0 (float, not int): the weights are floats, and CockroachDB rejects
    # a COALESCE that mixes a float expression with an int literal ("incompatible COALESCE expressions").
    remaining_expr = coalesce(
        coalesce(models.Spool.initial_weight, models.Filament.weight) - models.Spool.used_weight,
        0.0,
    )
    # ...including its max(..., 0) clamp, so an over-used spool contributes 0 rather than a
    # negative number and the group total still matches the sum of the per-spool values.
    # CASE, not func.greatest: greatest() is not portable across all four supported databases.
    remaining_expr = case((remaining_expr < 0, 0.0), else_=remaining_expr)
    return (
        # COUNT of the spool's id, not COUNT(*): the row an empty group is made of has a filament
        # but no spool, and counting rows would score that phantom as one spool.
        func.count(models.Spool.id).label("spool_count"),
        # Likewise a COUNT rather than a SUM of ones. It reads the same, but it stays an integer
        # on every backend and needs no zero-fallback -- where SUM would be DECIMAL on PostgreSQL
        # and CockroachDB, and NULL for an empty group.
        func.count(case((models.Spool.used_weight > 0, models.Spool.id))).label("in_use_count"),
        coalesce(func.sum(remaining_expr), 0.0).label("total_remaining_weight"),
        # Named apart from the `last_used` filter parameter: this is the group's aggregate, and
        # letting it shadow the parameter would hand a SQL expression to the filter builder.
        # Left NULL for a group with nothing in it -- a filament nobody has ever printed with has
        # no last-used date, and saying "never" is the client's job, not a zero's.
        func.max(models.Spool.last_used).label("last_used"),
    )


# The filters that describe a SPOOL rather than the filament it holds, by the name the caller
# passes them under. include_empty exists to list filaments with no spools, and none of these can
# say anything about such a filament -- so asking for both at once is a contradiction, not a
# query with a clever answer (see find_groups).
SPOOL_SCOPED_FILTERS = ("location", "lot_nr", "first_used", "last_used", "registered")


def _reject_spool_scoped_filters(group_by: str, filters: dict[str, object]) -> None:
    """Refuse an include_empty query on an unsupported axis or with filters on the spools themselves.

    "Which of these filaments are on Shelf A" has no answer for a filament that is nowhere: it
    would either drop every empty group (making the flag a no-op) or return the whole catalogue
    as empty. Both are worse than saying so. The same holds for a manufacturer.
    """
    if group_by not in ("filament", "vendor"):
        raise ValueError(
            f"include_empty is only supported when grouping by filament or vendor, not by '{group_by}'.",
        )
    named = [name for name in SPOOL_SCOPED_FILTERS if filters.get(name) is not None]
    if filters.get("extra_field_filters"):
        named.append("spool extra fields")
    if named:
        raise ValueError(
            f"include_empty cannot be combined with filters on the spools themselves "
            f"({', '.join(named)}); a filament with no spools has no value for them.",
        )


def _entities_with_their_spools_stmt(
    *,
    group_by: str,
    columns: tuple[ColumnElement, ...],
    allow_archived: bool,
    filament_name: str | None,
    filament_id: int | Sequence[int] | None,
    filament_material: str | None,
    filament_multi_color_direction: str | None,
    vendor_name: str | None,
    vendor_id: int | Sequence[int] | None,
) -> sqlalchemy.Select:
    """Select every matching filament (or vendor) with its spools outer-joined on, aggregates and all.

    The inverse of the usual grouping query: it reads its rows from the filaments (or the
    vendors) rather than from the spools, so an entity with no spools still produces one (see
    find_groups' include_empty). Only the FROM differs -- the caller groups, orders and pages it
    exactly like the spool-driven query.
    """
    # The archived rule is the one spool-level condition that reaches this query, and it has to
    # ride in the JOIN rather than the WHERE: hiding a filament's archived spools must leave the
    # filament standing as an empty group, where a WHERE would delete its row outright.
    join_cond = [models.Spool.filament_id == models.Filament.id]
    if not allow_archived:
        join_cond.append(_not_archived())
    if group_by == "vendor":
        # Vendor first, filaments and spools hanging off it by outer joins: a manufacturer with no
        # filaments is a row of NULLs for both, which the aggregates score as zero. No FULL OUTER
        # JOIN needed, and none available on MySQL. Filament filters then land in the WHERE and so
        # drop a vendor with no matching filament -- "the manufacturers of these filaments".
        stmt = (
            sqlalchemy.select(models.Vendor.id.label("group_key"), *columns)
            .select_from(models.Vendor)
            .outerjoin(models.Filament, models.Filament.vendor_id == models.Vendor.id)
            .outerjoin(models.Spool, sqlalchemy.and_(*join_cond))
        )
        filament_id_column, vendor_id_column = models.Filament.id, models.Vendor.id
    else:
        stmt = (
            sqlalchemy.select(models.Filament.id.label("group_key"), *columns)
            .select_from(models.Filament)
            .outerjoin(models.Spool, sqlalchemy.and_(*join_cond))
            .join(models.Filament.vendor, isouter=True)
        )
        filament_id_column, vendor_id_column = models.Filament.id, models.Filament.vendor_id
    return _apply_filament_filters(
        stmt,
        filament_id_column=filament_id_column,
        vendor_id_column=vendor_id_column,
        filament_name=filament_name,
        filament_id=filament_id,
        filament_material=filament_material,
        filament_multi_color_direction=filament_multi_color_direction,
        vendor_name=vendor_name,
        vendor_id=vendor_id,
    )


@dataclass(frozen=True)
class _OrderTerm:
    """One term of the total group order, reusable on a wrapped grouped query."""

    expr: ColumnElement
    order: SortOrder
    # The group-key tiebreak has always been a bare ASC; keep that exact ordering in both modes.
    nulls_last: bool = True


def _group_order_terms(
    order_exprs: dict[str, list[ColumnElement]],
    sort_by: dict[str, SortOrder] | None,
    *,
    default_expr: ColumnElement,
    group_col: ColumnElement,
    text_group_col: bool,
) -> list[_OrderTerm]:
    """Build the total order of groups, defaulting to the title, with the group key as tiebreak."""
    terms: list[_OrderTerm] = []
    applied_sort = False
    if sort_by:
        for fieldstr, order in sort_by.items():
            exprs = order_exprs.get(fieldstr)
            if exprs is None:
                continue
            terms.extend(_OrderTerm(expr, order) for expr in exprs)
            applied_sort = True
    if not applied_sort:
        terms.append(_OrderTerm(default_expr, SortOrder.ASC))
    # Break ties on the grouped column itself, so paging partitions the groups instead of
    # dropping or repeating one. Every ordering above can tie -- two filaments share a name, two
    # groups hold the same number of spools, and every empty group ties on all four aggregates --
    # and without a total order the database may answer "the first 20" and "the next 20" from two
    # different arrangements of the same rows.
    normalized_group_col = case_insensitive_sort_expr(group_col, force_text=text_group_col)
    terms.append(_OrderTerm(normalized_group_col, SortOrder.ASC, nulls_last=False))
    if normalized_group_col is not group_col:
        terms.append(_OrderTerm(group_col, SortOrder.ASC, nulls_last=False))
    return terms


def _group_order_clauses(
    terms: Sequence[_OrderTerm],
    exprs: Sequence[ColumnElement],
) -> list[Any]:
    """Build ORDER BY clauses for the given expressions, paired with their order terms."""
    clauses: list[Any] = []
    for term, expr in zip(terms, exprs, strict=True):
        if term.nulls_last:
            clauses.extend(order_by_clauses([expr], term.order))
        else:
            clauses.append(expr.asc() if term.order == SortOrder.ASC else expr.desc())
    return clauses


_EXTRA_SORT_PREFIXES = (
    ("filament.vendor.extra.", EntityType.vendor),
    ("filament.extra.", EntityType.filament),
)


async def _entity_sort_exprs(
    db: AsyncSession,
    stmt: sqlalchemy.Select,
    sort_by: dict[str, SortOrder] | None,
) -> tuple[sqlalchemy.Select, dict[str, list[ColumnElement]]]:
    """Resolve `filament.*` / `filament.vendor.*` sort keys to aggregate expressions.

    Columns are wrapped in MIN() so they stay valid aggregates on every axis (the value is constant
    within a filament group, and a vendor column within a vendor group). Extra fields are
    outer-joined (one row per entity and key, so no aggregate changes) and ordered typed like the
    entity endpoints do. Anything that doesn't resolve -- a key off the filament, a column or extra
    field that doesn't exist -- is skipped, the way find_groups has always ignored a sort key it
    doesn't know: the endpoint is released, and rejecting what it used to accept would break callers.
    """
    exprs: dict[str, list[ColumnElement]] = {}
    definitions: dict[EntityType, dict[str, ExtraField]] = {}
    for key in sort_by or {}:
        if key.startswith("group."):
            continue
        extra = next(((p, t) for p, t in _EXTRA_SORT_PREFIXES if key.startswith(p)), None)
        if extra is None:
            if not key.startswith("filament."):
                continue
            try:
                exprs[key] = [case_insensitive_sort_expr(func.min(parse_nested_field(models.Spool, key)))]
            except ValueError:
                continue
            continue
        prefix, entity_type = extra
        extra_key = key.removeprefix(prefix)
        if entity_type not in definitions:
            definitions[entity_type] = {f.key: f for f in await get_extra_fields(db, entity_type)}
        field = definitions[entity_type].get(extra_key)
        if field is None:
            continue
        join = extra_field_join(entity_type, extra_key)
        stmt = join.apply(stmt, models.Vendor.id if entity_type == EntityType.vendor else models.Filament.id)
        exprs[key] = [func.min(extra_field_sort_expr(join.value, field.field_type))]
    return stmt, exprs


async def _find_spool_paged_rows(
    *,
    db: AsyncSession,
    stmt: sqlalchemy.Select,
    order_terms: Sequence[_OrderTerm],
    offset: int,
    limit: int | None,
) -> list[Any]:
    """Fetch the groups intersecting a page of the globally ordered spool stream.

    Every order expression is labeled in the grouped query, then a window function sums each
    group's effective page units (its spools, or one for an empty group) using that exact total
    order. The outer query keeps only groups whose unit interval intersects the requested page.
    """
    if limit is not None and limit <= 0:
        return []
    order_labels = [f"group_order_{index}" for index in range(len(order_terms))]
    grouped_ordered = stmt.add_columns(
        *(term.expr.label(label) for term, label in zip(order_terms, order_labels, strict=True)),
    ).subquery()
    window_order = _group_order_clauses(order_terms, [grouped_ordered.c[label] for label in order_labels])
    group_units = case(
        (grouped_ordered.c.spool_count == 0, 1),
        else_=grouped_ordered.c.spool_count,
    )
    positioned = sqlalchemy.select(
        *grouped_ordered.c,
        group_units.label("effective_units"),
        func.sum(group_units).over(order_by=window_order, rows=(None, 0)).label("cumulative_units"),
    ).subquery()
    conditions = [positioned.c.cumulative_units > offset]
    if limit is not None:
        conditions.append(positioned.c.cumulative_units - positioned.c.effective_units < offset + limit)
    page_stmt = (
        sqlalchemy.select(*positioned.c)
        .where(*conditions)
        .order_by(*_group_order_clauses(order_terms, [positioned.c[label] for label in order_labels]))
    )
    return (await db.execute(page_stmt)).all()


def _page_spool_slice(
    *,
    spool_count: int,
    cumulative_end: int,
    effective_units: int,
    offset: int,
    limit: int | None,
) -> tuple[int, int]:
    """Compute a group's (page_spool_offset, page_spool_count) from its cumulative positions."""
    if spool_count == 0:
        return 0, 0
    cumulative_start = cumulative_end - effective_units
    slice_start = max(offset, cumulative_start)
    slice_end = cumulative_end if limit is None else min(offset + limit, cumulative_end)
    return slice_start - cumulative_start, max(slice_end - slice_start, 0)


async def find_groups(
    *,
    db: AsyncSession,
    group_by: str,
    page_by: str = "groups",
    filament_name: str | None = None,
    filament_id: int | Sequence[int] | None = None,
    filament_material: str | None = None,
    filament_multi_color_direction: str | None = None,
    vendor_name: str | None = None,
    vendor_id: int | Sequence[int] | None = None,
    location: str | None = None,
    lot_nr: str | None = None,
    allow_archived: bool = False,
    first_used: str | None = None,
    last_used: str | None = None,
    registered: str | None = None,
    extra_field_filters: dict[str, str] | None = None,
    filament_extra_field_filters: dict[str, str] | None = None,
    vendor_extra_field_filters: dict[str, str] | None = None,
    sort_by: dict[str, SortOrder] | None = None,
    limit: int | None = None,
    offset: int = 0,
    include_empty: bool = False,
    preview: bool = False,
) -> SpoolGroupsPage:
    """Group matching spools by one axis and return per-group aggregates.

    Aggregation, group ordering and pagination happen in the database. With `page_by="groups"`
    (the default), pagination is over groups, so a group is never split across pages and its
    aggregates are always complete. With `page_by="spools"`, limit/offset count page units in the
    globally ordered spool stream: a group may be split across page boundaries and appears on
    every page it intersects, carrying `page_spool_offset` and `page_spool_count` for its slice
    while its aggregates stay complete. Empty groups count as one page unit so they remain
    reachable.

    `include_empty` adds the filaments that match but hold no matching spools, as groups of zero
    (#1092). Grouping normally reads its groups off the spools, so a filament nobody owns a spool
    of cannot produce one and vanishes -- which reads as "in stock" when it means the opposite.
    The flag turns the query around to select FROM the filaments and outer-join the spools onto
    them; a filament with none still yields its row, and the aggregates above are written to come
    out as zero for it. Everything past this point -- ordering, paging, hydration -- is the same
    code either way. Only `group_by="filament"` and `"vendor"` support it, and only without
    spool-level filters (see _reject_spool_scoped_filters). For vendor it lists the manufacturers,
    so the group of filaments with NO manufacturer (key null) does not appear in that mode.

    `group_by="vendor"` groups also carry `filament_count`, the distinct filaments behind the
    group: with include_empty every matching filament of the manufacturer, otherwise only those
    that have a matching spool.

    `preview` attaches a few members to each group on the filament and vendor axes (see
    _attach_previews); other axes ignore it.

    Returns the requested page of groups plus the totals over all matching groups.
    """
    if page_by not in ("groups", "spools"):
        raise ValueError(f"Invalid page_by value '{page_by}'. Must be 'groups' or 'spools'.")
    aggregates = _group_aggregates()
    spool_count, in_use_count, total_remaining, last_used_agg = aggregates
    columns = (*aggregates, *_axis_columns(group_by))
    # The filters the spool-driven query applies, kept in one place because the preview query has
    # to apply exactly the same ones.
    spool_filters: dict[str, Any] = {
        "filament_name": filament_name,
        "filament_id": filament_id,
        "filament_material": filament_material,
        "filament_multi_color_direction": filament_multi_color_direction,
        "vendor_name": vendor_name,
        "vendor_id": vendor_id,
        "location": location,
        "lot_nr": lot_nr,
        "allow_archived": allow_archived,
        "first_used": first_used,
        "last_used": last_used,
        "registered": registered,
    }

    if include_empty:
        _reject_spool_scoped_filters(
            group_by,
            {
                "location": location,
                "lot_nr": lot_nr,
                "first_used": first_used,
                "last_used": last_used,
                "registered": registered,
                "extra_field_filters": extra_field_filters,
            },
        )
        group_col, title_col = EMPTY_GROUP_COLUMNS[group_by]
        stmt = _entities_with_their_spools_stmt(
            group_by=group_by,
            columns=columns,
            allow_archived=allow_archived,
            filament_name=filament_name,
            filament_id=filament_id,
            filament_material=filament_material,
            filament_multi_color_direction=filament_multi_color_direction,
            vendor_name=vendor_name,
            vendor_id=vendor_id,
        )
    else:
        group_col, title_col, extra_join = await _resolve_group_by(db, group_by)
        stmt = _apply_spool_filters(
            sqlalchemy.select(group_col.label("group_key"), *columns),
            **spool_filters,
        )
        if extra_join is not None:
            stmt = extra_join.apply(stmt, models.Spool.id)
        stmt = await apply_extra_field_filters_and_sort(
            db=db,
            stmt=stmt,
            base_obj=models.Spool,
            entity_type=EntityType.spool,
            extra_field_filters=extra_field_filters,
            sort_by=None,
        )

    # A filament's (or its vendor's) extra fields describe the filament, so they apply either way
    # -- reached through the spool in one query and off the filament directly in the other. In the
    # vendor listing that makes them WHERE conditions on the outer-joined filament, so a vendor
    # filter on an extra field also drops a filament-less vendor (its Filament.id is NULL).
    stmt = await apply_spool_related_extra_filters(
        db=db,
        stmt=stmt,
        filament_filters=filament_extra_field_filters,
        vendor_filters=vendor_extra_field_filters,
        link_column=models.Filament.id if include_empty else models.Spool.filament_id,
    )
    stmt = stmt.group_by(group_col)

    # Total number of matching groups (before pagination), the sums of two aggregates over them,
    # and the total page units (spools, with each empty group counting as one unit), all from the
    # one query over the grouped subquery. SUM of no rows is NULL, folded to zero in Python rather
    # than with COALESCE: CockroachDB sums an INT column to DECIMAL and rejects an int or float
    # literal as the COALESCE fallback. The sums come back as DECIMAL on PostgreSQL and
    # CockroachDB, hence the conversions below.
    grouped = stmt.order_by(None).subquery()
    effective_units = case((grouped.c.spool_count == 0, 1), else_=grouped.c.spool_count)
    count_stmt = sqlalchemy.select(
        func.count(),
        func.sum(grouped.c.spool_count),
        func.sum(grouped.c.total_remaining_weight),
        func.sum(effective_units),
    ).select_from(grouped)
    total_count, total_spools, total_remaining_sum, total_page_units_sum = (await db.execute(count_stmt)).one()

    # Group ordering. Every option is an aggregate (or the grouped column), so no non-grouped
    # bare column is referenced — portable across SQLite, PostgreSQL, MySQL and CockroachDB.
    # Ordering by `group.last_used` ranks each group by its most recently used spool, which is
    # what a library sorted on "last used" is expected to show; groups holding nothing but
    # unused spools aggregate to NULL and belong at the bottom, hence order_by_clauses.
    # Each option is a list: `group.vendor_name` is the manufacturer's name and then its id, so two
    # vendors sharing a name do not interleave across pages. Aggregates, like the title, because the
    # filament axis groups by filament and a bare Vendor column would not be grouped; a filament
    # with no manufacturer is NULL on both and so goes last (order_by_clauses). It exists for paging
    # filament groups in manufacturer sections.
    order_exprs = {
        "group.spool_count": [spool_count],
        "group.in_use_count": [in_use_count],
        "group.total_remaining": [total_remaining],
        "group.last_used": [last_used_agg],
        "group.title": [case_insensitive_sort_expr(func.min(title_col), force_text=True)],
        "group.vendor_name": [
            case_insensitive_sort_expr(func.min(models.Vendor.name)),
            func.min(models.Vendor.id),
        ],
        "group.filament_count": [func.count(sqlalchemy.distinct(models.Filament.id))],
    }
    stmt, entity_exprs = await _entity_sort_exprs(db, stmt, sort_by)
    order_exprs.update(entity_exprs)
    order_terms = _group_order_terms(
        order_exprs,
        sort_by,
        default_expr=case_insensitive_sort_expr(func.min(title_col), force_text=True),
        group_col=group_col,
        text_group_col=group_by not in ("filament", "vendor"),
    )

    if page_by == "spools":
        rows = await _find_spool_paged_rows(
            db=db,
            stmt=stmt,
            order_terms=order_terms,
            offset=offset,
            limit=limit,
        )
    else:
        stmt = stmt.order_by(*_group_order_clauses(order_terms, [term.expr for term in order_terms]))
        if limit is not None:
            stmt = stmt.offset(offset).limit(limit)
        rows = (await db.execute(stmt)).all()

    # Hydrate the grouped entity for the header (filament/vendor). The value-keyed axes —
    # material, location, extra fields — are their own header and need nothing.
    keys = [row.group_key for row in rows if row.group_key is not None]
    filament_map: dict[int, models.Filament] = {}
    vendor_map: dict[int, models.Vendor] = {}
    if group_by == "filament" and keys:
        fstmt = (
            sqlalchemy.select(models.Filament)
            .where(models.Filament.id.in_(keys))
            .options(joinedload(models.Filament.vendor))
        )
        filament_map = {f.id: f for f in (await db.execute(fstmt)).unique().scalars().all()}
    elif group_by == "vendor" and keys:
        vstmt = sqlalchemy.select(models.Vendor).where(models.Vendor.id.in_(keys))
        vendor_map = {v.id: v for v in (await db.execute(vstmt)).unique().scalars().all()}

    results: list[SpoolGroupResult] = []
    for row in rows:
        group_spool_count = int(row.spool_count or 0)
        page_spool_offset, page_spool_count = (
            _page_spool_slice(
                spool_count=group_spool_count,
                cumulative_end=int(row.cumulative_units),
                effective_units=int(row.effective_units),
                offset=offset,
                limit=limit,
            )
            if page_by == "spools"
            else (None, None)
        )
        results.append(
            SpoolGroupResult(
                key=row.group_key,
                spool_count=group_spool_count,
                in_use_count=int(row.in_use_count or 0),
                total_remaining_weight=float(row.total_remaining_weight or 0),
                last_used=row.last_used,
                filament=filament_map.get(row.group_key) if group_by == "filament" else None,
                vendor=vendor_map.get(row.group_key) if group_by == "vendor" else None,
                filament_count=int(row.filament_count or 0) if group_by == "vendor" else None,
                page_spool_offset=page_spool_offset,
                page_spool_count=page_spool_count,
            ),
        )
    if preview:
        await _attach_previews(
            db=db,
            group_by=group_by,
            results=results,
            keys=keys,
            spool_filters=spool_filters,
            extra_field_filters=extra_field_filters,
            filament_extra_field_filters=filament_extra_field_filters,
            vendor_extra_field_filters=vendor_extra_field_filters,
        )
    return SpoolGroupsPage(
        groups=results,
        total_count=total_count,
        total_page_units=int(total_page_units_sum or 0) if page_by == "spools" else int(total_count),
        total_spools=int(total_spools or 0),
        total_remaining_weight=float(total_remaining_sum or 0),
    )


async def _attach_previews(
    *,
    db: AsyncSession,
    group_by: str,
    results: list[SpoolGroupResult],
    keys: list[int],
    spool_filters: dict[str, Any],
    extra_field_filters: dict[str, str] | None,
    filament_extra_field_filters: dict[str, str] | None,
    vendor_extra_field_filters: dict[str, str] | None,
) -> None:
    """Give each group a few of its members, from ONE query for the whole page.

    The members are sliced per group in Python: the alternative, a top-N-per-group, needs a window
    function (or a LATERAL join) that is not worth it for at most a page of groups. Only the
    filament and vendor axes have members to show; the rest are left untouched.
    """
    if not keys:
        return
    if group_by == "filament":
        await _attach_spool_previews(
            db=db,
            results=results,
            keys=keys,
            spool_filters=spool_filters,
            extra_field_filters=extra_field_filters,
            filament_extra_field_filters=filament_extra_field_filters,
            vendor_extra_field_filters=vendor_extra_field_filters,
        )
    elif group_by == "vendor":
        await _attach_filament_previews(
            db=db,
            results=results,
            keys=keys,
            spool_filters=spool_filters,
            filament_extra_field_filters=filament_extra_field_filters,
            vendor_extra_field_filters=vendor_extra_field_filters,
        )


async def _attach_spool_previews(
    *,
    db: AsyncSession,
    results: list[SpoolGroupResult],
    keys: list[int],
    spool_filters: dict[str, Any],
    extra_field_filters: dict[str, str] | None,
    filament_extra_field_filters: dict[str, str] | None,
    vendor_extra_field_filters: dict[str, str] | None,
) -> None:
    """Fill filament groups' `spools`."""
    # The very same filter builder the group's aggregates went through, so a pip can never
    # disagree with `spool_count`: whatever the group counted is what it may show. Only the
    # columns the preview needs are selected, not whole ORM spools.
    stmt = _apply_spool_filters(
        sqlalchemy.select(
            models.Spool.id,
            models.Spool.filament_id,
            models.Spool.initial_weight,
            models.Spool.used_weight,
            models.Filament.weight,
        ),
        **spool_filters,
    ).where(models.Spool.filament_id.in_(keys))
    stmt = await apply_extra_field_filters_and_sort(
        db=db,
        stmt=stmt,
        base_obj=models.Spool,
        entity_type=EntityType.spool,
        extra_field_filters=extra_field_filters,
        sort_by=None,
    )
    stmt = await apply_spool_related_extra_filters(
        db=db,
        stmt=stmt,
        filament_filters=filament_extra_field_filters,
        vendor_filters=vendor_extra_field_filters,
        link_column=models.Spool.filament_id,
    )
    by_filament: dict[int, list[SpoolGroupPreviewSpool]] = {key: [] for key in keys}
    for row in (await db.execute(stmt.order_by(models.Spool.id.asc()))).all():
        members = by_filament[row.filament_id]
        if len(members) >= PREVIEW_SPOOL_LIMIT:
            continue
        # The same fallback and clamp as Spool.from_db, so a pip matches the spool endpoint.
        initial = row.initial_weight if row.initial_weight is not None else row.weight
        members.append(
            SpoolGroupPreviewSpool(
                id=row.id,
                initial_weight=initial,
                remaining_weight=None if initial is None else max(initial - row.used_weight, 0),
            ),
        )
    for group in results:
        if group.key is not None:
            group.spools = by_filament[group.key]


async def _attach_filament_previews(
    *,
    db: AsyncSession,
    results: list[SpoolGroupResult],
    keys: list[int],
    spool_filters: dict[str, Any],
    filament_extra_field_filters: dict[str, str] | None,
    vendor_extra_field_filters: dict[str, str] | None,
) -> None:
    """Fill vendor groups' `filaments`."""
    # Vendor groups preview the manufacturer's filaments that match the filament-level filters.
    # In the spool-driven mode that is any such filament of the vendor, not only those with a
    # matching spool: the preview is a swatch strip for the manufacturer, and `filament_count`
    # is the number that says how many actually hold stock.
    stmt = _apply_filament_filters(
        sqlalchemy.select(
            models.Filament.id,
            models.Filament.vendor_id,
            models.Filament.color_hex,
            models.Filament.multi_color_hexes,
            models.Filament.multi_color_direction,
        ).join(models.Filament.vendor, isouter=True),
        filament_id_column=models.Filament.id,
        filament_name=spool_filters["filament_name"],
        filament_id=spool_filters["filament_id"],
        filament_material=spool_filters["filament_material"],
        filament_multi_color_direction=spool_filters["filament_multi_color_direction"],
        vendor_name=spool_filters["vendor_name"],
        vendor_id=spool_filters["vendor_id"],
    ).where(models.Filament.vendor_id.in_(keys))
    stmt = await apply_spool_related_extra_filters(
        db=db,
        stmt=stmt,
        filament_filters=filament_extra_field_filters,
        vendor_filters=vendor_extra_field_filters,
        link_column=models.Filament.id,
    )
    by_vendor: dict[int, list[SpoolGroupPreviewFilament]] = {key: [] for key in keys}
    for row in (
        await db.execute(stmt.order_by(*order_by_clauses([models.Filament.name], SortOrder.ASC), models.Filament.id))
    ).all():
        members = by_vendor[row.vendor_id]
        if len(members) < PREVIEW_FILAMENT_LIMIT:
            members.append(
                SpoolGroupPreviewFilament(
                    id=row.id,
                    color_hex=_sanitize_color_hex(row.color_hex),
                    multi_color_hexes=_sanitize_multi_color_hexes(row.multi_color_hexes),
                    multi_color_direction=row.multi_color_direction,
                ),
            )
    for group in results:
        if group.key is not None:
            group.filaments = by_vendor[group.key]


async def update(
    *,
    db: AsyncSession,
    spool_id: int,
    data: dict,
) -> models.Spool:
    """Update the fields of a spool object."""
    spool = await get_by_id(db, spool_id)
    for k, v in data.items():
        if k == "filament_id":
            spool.filament = await filament.get_by_id(db, v)
            # If there is no initial_weight, calculate it from the filament weight
            if spool.initial_weight is None and spool.filament.weight is not None:
                spool.initial_weight = spool.filament.weight

        elif k == "remaining_weight":
            if spool.initial_weight is None:
                raise ItemCreateError("remaining_weight can only be used if initial_weight is set.")
            spool.used_weight = max(spool.initial_weight - v, 0)
        elif isinstance(v, datetime):
            setattr(spool, k, utc_timezone_naive(v))
        elif k == "extra":
            # Merged per key, the same as a filament's and a vendor's: only the keys present
            # in the patch are touched, and a null value means the spool has no value for
            # that field, so its row is dropped and not re-added — that is how a value that
            # has been set gets cleared.
            spool.extra = [f for f in spool.extra if f.key not in v]
            spool.extra.extend([models.SpoolField(key=k, value=v) for k, v in v.items() if v is not None])
        else:
            setattr(spool, k, v)
    await db.commit()
    await spool_changed(spool, EventType.UPDATED)
    return spool


async def delete(db: AsyncSession, spool_id: int) -> None:
    """Delete a spool object."""
    spool = await get_by_id(db, spool_id)
    await db.delete(spool)
    # Commit before notifying so the deletion is durable and visible to subsequent
    # requests; post-commit notification must be the last, infallible step.
    await db.commit()
    await spool_changed(spool, EventType.DELETED)


async def clear_extra_field(db: AsyncSession, key: str) -> None:
    """Delete all extra fields with a specific key."""
    await db.execute(
        sqlalchemy.delete(models.SpoolField).where(models.SpoolField.key == key),
    )
    await db.commit()


async def use_weight_safe(db: AsyncSession, spool_id: int, weight: float) -> None:
    """Consume filament from a spool by weight in a way that is safe against race conditions.

    Args:
        db (AsyncSession): Database session
        spool_id (int): Spool ID
        weight (float): Filament weight to consume, in grams

    """
    await db.execute(
        sqlalchemy.update(models.Spool)
        .where(models.Spool.id == spool_id)
        .values(
            used_weight=case(
                (models.Spool.used_weight + weight >= 0.0, models.Spool.used_weight + weight),
                else_=0.0,  # Set used_weight to 0 if the result would be negative
            ),
        ),
    )


async def use_weight(db: AsyncSession, spool_id: int, weight: float) -> models.Spool:
    """Consume filament from a spool by weight.

    Increases the used_weight attribute of the spool.
    Updates the first_used and last_used attributes where appropriate.

    Args:
        db (AsyncSession): Database session
        spool_id (int): Spool ID
        weight (float): Filament weight to consume, in grams

    Returns:
        models.Spool: Updated spool object

    """
    await use_weight_safe(db, spool_id, weight)

    spool = await get_by_id(db, spool_id)

    if spool.first_used is None:
        spool.first_used = datetime.utcnow().replace(microsecond=0)
    spool.last_used = datetime.utcnow().replace(microsecond=0)

    await db.commit()
    await spool_changed(spool, EventType.UPDATED)
    return spool


async def use_length(db: AsyncSession, spool_id: int, length: float) -> models.Spool:
    """Consume filament from a spool by length.

    Increases the used_weight attribute of the spool.
    Updates the first_used and last_used attributes where appropriate.

    Args:
        db (AsyncSession): Database session
        spool_id (int): Spool ID
        length (float): Length of filament to consume, in mm

    Returns:
        models.Spool: Updated spool object

    """
    # Get filament diameter and density
    result = await db.execute(
        sqlalchemy.select(models.Filament.diameter, models.Filament.density)
        .join(models.Spool, models.Spool.filament_id == models.Filament.id)
        .where(models.Spool.id == spool_id),
    )
    try:
        filament_info = result.one()
    except NoResultFound as exc:
        raise ItemNotFoundError("Filament not found for spool.") from exc

    # Calculate and use weight
    weight = weight_from_length(
        length=length,
        diameter=filament_info[0],
        density=filament_info[1],
    )
    await use_weight_safe(db, spool_id, weight)

    # Get spool with new weight and update first_used and last_used
    spool = await get_by_id(db, spool_id)

    if spool.first_used is None:
        spool.first_used = datetime.utcnow().replace(microsecond=0)
    spool.last_used = datetime.utcnow().replace(microsecond=0)

    await db.commit()
    await spool_changed(spool, EventType.UPDATED)
    return spool


async def measure(db: AsyncSession, spool_id: int, weight: float) -> models.Spool:
    """Record usage based on current gross weight of spool.

    Increases the used_weight attribute of the spool.
    Updates the first_used and last_used attributes where appropriate.

    Args:
        db (AsyncSession): Database session
        spool_id (int): Spool ID
        weight (float): Length of filament to consume, in mm

    Returns:
        models.Spool: Updated spool object

    """
    spool_result = await db.execute(
        sqlalchemy.select(models.Spool.initial_weight, models.Spool.used_weight, models.Spool.spool_weight).where(
            models.Spool.id == spool_id,
        ),
    )

    try:
        spool_info = spool_result.one()
    except NoResultFound as exc:
        raise SpoolMeasureError("Spool not found.") from exc

    initial_weight = spool_info[0]
    spool_weight = spool_info[2]
    # A tare of 0 is a real value (a refill wound on no spool), so only a missing one is looked
    # up further down the chain.
    if initial_weight is None or initial_weight == 0 or spool_weight is None:
        # Get filament weight and spool_weight, and the vendor's empty spool weight as the
        # level below that. The vendor is joined with an outer join on purpose: a filament
        # without a vendor still has to return its row.
        result = await db.execute(
            sqlalchemy.select(
                models.Filament.weight,
                models.Filament.spool_weight,
                models.Vendor.empty_spool_weight,
            )
            .join(models.Spool, models.Spool.filament_id == models.Filament.id)
            .outerjoin(models.Vendor, models.Filament.vendor_id == models.Vendor.id)
            .where(models.Spool.id == spool_id),
        )
        try:
            filament_info = result.one()
        except NoResultFound as exc:
            raise ItemNotFoundError("Filament not found for spool.") from exc

        if spool_weight is None:
            # The filament's tare, and failing that its vendor's. A filament's tare is only a
            # copy of the vendor's, taken when the filament was created, so a tare the vendor
            # was given later never reached it - the same order create() resolves it in.
            spool_weight = filament_info[1] if filament_info[1] is not None else filament_info[2]

        if initial_weight is None or initial_weight == 0:
            initial_weight = filament_info[0] if filament_info[0] is not None else 0

    if initial_weight is None or initial_weight == 0:
        raise SpoolMeasureError("Initial weight is not set.")

    # Nothing in the chain - spool, filament, vendor - knows what an empty spool weighs. Unlike a
    # missing initial weight that is not fatal — it just means the reading is taken
    # as the filament alone — so treat the tare as zero rather than raising a
    # TypeError out of the arithmetic below (which surfaced as a bare 500).
    if spool_weight is None:
        spool_weight = 0

    initial_gross_weight = initial_weight + spool_weight

    # if the measurement is greater than the initial weight, set the initial weight to the measurement
    if weight > initial_gross_weight:
        return await reset_initial_weight(db, spool_id, weight - spool_weight)

    # Calculate the current net weight
    current_use = initial_gross_weight - spool_info[1]

    # Calculate the weight used since last measure
    weight_to_use = current_use - weight

    # If the measured weight is less than the empty weight, use the rest of the spool
    if (initial_gross_weight - weight_to_use) < spool_weight:
        weight_to_use = current_use - spool_weight

    return await use_weight(db, spool_id, weight_to_use)


async def find_locations(
    *,
    db: AsyncSession,
) -> list[str]:
    """Find a list of spool locations by searching for distinct values in the spool table."""
    stmt = sqlalchemy.select(models.Spool.location).distinct()
    rows = await db.execute(stmt)
    return [row[0] for row in rows.all() if row[0] is not None]


async def find_lot_numbers(
    *,
    db: AsyncSession,
) -> list[str]:
    """Find a list of spool lot numbers by searching for distinct values in the spool table."""
    stmt = sqlalchemy.select(models.Spool.lot_nr).distinct()
    rows = await db.execute(stmt)
    return [row[0] for row in rows.all() if row[0] is not None]


async def spool_changed(spool: models.Spool, typ: EventType) -> None:
    """Notify websocket clients that a spool has changed."""
    try:
        await websocket_manager.send(
            ("spool", str(spool.id)),
            SpoolEvent(
                type=typ,
                resource="spool",
                date=datetime.utcnow(),
                payload=Spool.from_db(spool),
            ),
        )
    except Exception:
        # Important to have a catch-all here since we don't want to stop the call if this fails.
        logger.exception("Failed to send websocket message")


async def reset_initial_weight(db: AsyncSession, spool_id: int, weight: float) -> models.Spool:
    """Reset inital weight to new weight and used_weight to 0."""
    spool = await get_by_id(db, spool_id)

    spool.initial_weight = weight
    spool.used_weight = 0
    await db.commit()
    await spool_changed(spool, EventType.UPDATED)
    return spool


async def rename_location(
    *,
    db: AsyncSession,
    current_name: str,
    new_name: str,
) -> None:
    """Rename all spools with the current location name to the new name."""
    await db.execute(
        sqlalchemy.update(models.Spool).where(models.Spool.location == current_name).values(location=new_name),
    )
    await db.commit()


async def rename_field_value(
    *,
    db: AsyncSession,
    field: str,
    value: str,
    new_value: str,
) -> int:
    """Replace one value of one spool field wherever it occurs, in a single statement.

    rename_location generalised from location to the spool's other string fields, including its
    custom ones. A client that has grouped spools by a field can rename a whole group this way
    without reading out its members and patching them one at a time -- which it could only do
    for the spools it had actually paged in, and not atomically.

    Only fields the SPOOL owns can be renamed. A filament's material or vendor is a property of
    another entity: rewriting it "for these spools" would change filaments other spools share.

    Archived spools are included -- the value is the value, and skipping them would silently
    leave half the spools behind.

    Like rename_location, no spool event is broadcast per row. The change is one statement over
    what may be hundreds of spools, and that fan-out is exactly what the websocket layer avoids
    elsewhere; other clients pick the change up on their next load.

    Returns the number of spools changed.
    """
    if field == "location":
        if len(new_value) > LOCATION_MAX_LENGTH:
            raise ValueError(f"A location can be at most {LOCATION_MAX_LENGTH} characters.")
        stmt = sqlalchemy.update(models.Spool).where(models.Spool.location == value).values(location=new_value)
    elif field.startswith(EXTRA_FIELD_PREFIX):
        field_key = _extra_field_key(await get_extra_fields(db, EntityType.spool), field)
        # Match on the DB-decoded scalar, so which JSON encoding wrote the value doesn't matter;
        # store the new one the way the rest of the API does.
        stmt = (
            sqlalchemy.update(models.SpoolField)
            .where(
                sqlalchemy.and_(
                    models.SpoolField.key == field_key,
                    extra_field_value_text(models.SpoolField.value) == value,
                ),
            )
            .values(value=json.dumps(new_value, ensure_ascii=False))
        )
    else:
        raise ValueError(
            f"Cannot rename values of '{field}'. Only fields the spool itself owns can be renamed: "
            f"location, or '{EXTRA_FIELD_PREFIX}<spool extra field key>'.",
        )

    result = await db.execute(stmt)
    await db.commit()
    return result.rowcount
