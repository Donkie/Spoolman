"""Integration tests for the Spool group (aggregate) API endpoint."""

import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from ..conftest import URL


@dataclass
class Fixture:
    filament: dict[str, Any]
    spool_ids: list[int]


@pytest.fixture(scope="module")
def group_spools(random_filament_mod: dict[str, Any]) -> Iterable[Fixture]:
    """Two non-archived spools (1000 g + 400 g remaining) and one archived, on one filament."""
    filament_id = random_filament_mod["id"]
    spool_ids: list[int] = []
    for payload in (
        {"filament_id": filament_id, "remaining_weight": 1000, "location": "Shelf A"},
        {"filament_id": filament_id, "remaining_weight": 400, "location": "Shelf B"},
        {"filament_id": filament_id, "remaining_weight": 1000, "archived": True, "location": "Shelf B"},
    ):
        result = httpx.post(f"{URL}/api/v1/spool", json=payload)
        result.raise_for_status()
        spool_ids.append(result.json()["id"])

    yield Fixture(filament=random_filament_mod, spool_ids=spool_ids)

    for spool_id in spool_ids:
        httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()


def test_group_by_filament(group_spools: Fixture):
    """Grouping by filament returns one group with correct aggregates over non-archived spools."""
    filament_id = group_spools.filament["id"]
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={"group_by": "filament", "filament.id": str(filament_id)},
    )
    result.raise_for_status()
    assert result.headers["x-total-count"] == "1"

    groups = result.json()
    assert len(groups) == 1
    group = groups[0]
    assert group["group_by"] == "filament"
    assert group["key"] == str(filament_id)
    assert group["spool_count"] == 2  # archived excluded by default
    assert group["in_use_count"] == 1  # the 400 g spool has been used
    assert group["total_remaining_weight"] == pytest.approx(1400)
    assert group["filament"]["id"] == filament_id


def test_group_by_filament_allow_archived(group_spools: Fixture):
    """allow_archived includes the archived spool in the aggregates."""
    filament_id = group_spools.filament["id"]
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={"group_by": "filament", "filament.id": str(filament_id), "allow_archived": "true"},
    )
    result.raise_for_status()
    group = result.json()[0]
    assert group["spool_count"] == 3
    assert group["total_remaining_weight"] == pytest.approx(2400)


def test_group_by_location(group_spools: Fixture):
    """Grouping by location yields one group per location, scoped by the filament filter."""
    filament_id = group_spools.filament["id"]
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={"group_by": "location", "filament.id": str(filament_id), "sort": "group.title:asc"},
    )
    result.raise_for_status()
    assert result.headers["x-total-count"] == "2"

    groups = result.json()
    assert [group["key"] for group in groups] == ["Shelf A", "Shelf B"]
    assert [group["spool_count"] for group in groups] == [1, 1]
    # Location groups embed no filament/vendor object.
    assert "filament" not in groups[0]


def test_group_pagination(group_spools: Fixture):
    """limit/offset paginate whole groups; x-total-count reports the total group count."""
    filament_id = group_spools.filament["id"]
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={
            "group_by": "location",
            "filament.id": str(filament_id),
            "sort": "group.title:asc",
            "limit": 1,
            "offset": 1,
        },
    )
    result.raise_for_status()
    assert result.headers["x-total-count"] == "2"
    groups = result.json()
    assert len(groups) == 1
    assert groups[0]["key"] == "Shelf B"


def test_group_total_remaining_clamps_over_used_spool(random_filament: dict[str, Any]):
    """An over-used spool contributes 0, not a negative, keeping the group total equal to the per-spool sum."""
    filament_id = random_filament["id"]
    spool_ids: list[int] = []
    # One healthy spool (300 g left) and one used past empty (per-spool remaining clamps to 0).
    for payload in (
        {"filament_id": filament_id, "initial_weight": 500, "used_weight": 200},
        {"filament_id": filament_id, "initial_weight": 500, "used_weight": 800},
    ):
        result = httpx.post(f"{URL}/api/v1/spool", json=payload)
        result.raise_for_status()
        spool_ids.append(result.json()["id"])

    try:
        result = httpx.get(f"{URL}/api/v1/spool/{spool_ids[1]}")
        result.raise_for_status()
        assert result.json()["remaining_weight"] == pytest.approx(0)

        result = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={"group_by": "filament", "filament.id": str(filament_id)},
        )
        result.raise_for_status()
        group = result.json()[0]
        # Without the clamp this would be 300 + (-300) = 0.
        assert group["total_remaining_weight"] == pytest.approx(300)
    finally:
        for spool_id in spool_ids:
            httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()


def test_group_invalid_group_by():
    """An unsupported group_by is rejected."""
    result = httpx.get(f"{URL}/api/v1/spool/group", params={"group_by": "banana"})
    assert result.status_code == 400


@pytest.mark.parametrize("order", ["desc", "asc"])
def test_group_sort_last_used_puts_unused_groups_last(
    random_filament: dict[str, Any],
    random_empty_filament: dict[str, Any],
    order: str,
):
    """A filament whose spools have never been used sorts last, in both directions.

    A group's `last_used` is the max over its spools, so a group of nothing but unused spools
    aggregates to NULL. PostgreSQL and CockroachDB sort NULLs first on DESC, which floated
    every never-used filament to the top of the library (#984, #985); SQLite and MariaDB did
    the same on ASC. "Never used" is the absence of a date, not the newest or the oldest one,
    so it belongs at the bottom whichever way the list points.
    """
    used_id = random_filament["id"]
    unused_id = random_empty_filament["id"]
    spool_ids: list[int] = []
    # The second filament carries no weight, so its spools are created bare -- which is
    # exactly the case under test: nothing used, nothing dated.
    for payload in (
        {"filament_id": used_id, "remaining_weight": 1000},
        {"filament_id": unused_id},
        {"filament_id": unused_id},
    ):
        result = httpx.post(f"{URL}/api/v1/spool", json=payload)
        result.raise_for_status()
        spool_ids.append(result.json()["id"])

    try:
        # Only the first filament's spool has ever been used, so only its group has a date.
        result = httpx.put(f"{URL}/api/v1/spool/{spool_ids[0]}/use", json={"use_weight": 100})
        result.raise_for_status()

        result = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={
                "group_by": "filament",
                "filament.id": f"{used_id},{unused_id}",
                "sort": f"group.last_used:{order}",
            },
        )
        result.raise_for_status()
        groups = result.json()
        assert [group["key"] for group in groups] == [str(used_id), str(unused_id)]
        assert groups[1].get("last_used") is None
    finally:
        for spool_id in spool_ids:
            httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()


@dataclass
class ExtraFixture:
    filament_id: int
    field_key: str
    other_field_key: str
    spool_ids: list[int]


@pytest.fixture
def extra_field_spools(random_filament: dict[str, Any]) -> Iterable[ExtraFixture]:
    """Spools carrying a "shelf" text field: two on A, one on B, one with the field unset.

    A second, unrelated text field is set on every spool so a query can both group by one
    extra field and filter by another.
    """
    field_key = f"shelf_{uuid.uuid4().hex[:8]}"
    other_field_key = f"room_{uuid.uuid4().hex[:8]}"
    for key, name in ((field_key, "Shelf"), (other_field_key, "Room")):
        httpx.post(f"{URL}/api/v1/field/spool/{key}", json={"name": name, "field_type": "text"}).raise_for_status()

    filament_id = random_filament["id"]
    spool_ids: list[int] = []
    for shelf in ("A", "A", "B", None):
        extra = {other_field_key: json.dumps("Workshop")}
        if shelf is not None:
            extra[field_key] = json.dumps(shelf)
        result = httpx.post(f"{URL}/api/v1/spool", json={"filament_id": filament_id, "extra": extra})
        result.raise_for_status()
        spool_ids.append(result.json()["id"])

    yield ExtraFixture(
        filament_id=filament_id,
        field_key=field_key,
        other_field_key=other_field_key,
        spool_ids=spool_ids,
    )

    for spool_id in spool_ids:
        httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()
    for key in (field_key, other_field_key):
        httpx.delete(f"{URL}/api/v1/field/spool/{key}").raise_for_status()


def _counts_by_key(groups: list[dict[str, Any]]) -> dict[str | None, int]:
    """Group spool counts keyed by group key.

    Keyed rather than ordered because none of these tests are about ordering -- the dashboard
    orders its cards from its own saved layout anyway. (Group ordering itself no longer varies
    by database: order_by_clauses puts a NULL key last everywhere, where the four used to
    disagree.)
    """
    return {group.get("key"): group["spool_count"] for group in groups}


def test_group_by_extra_field(extra_field_spools: ExtraFixture):
    """Grouping by a spool extra field keys on the decoded value, with a null group for unset."""
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={
            "group_by": f"extra.{extra_field_spools.field_key}",
            "filament.id": str(extra_field_spools.filament_id),
        },
    )
    result.raise_for_status()
    assert result.headers["x-total-count"] == "3"

    groups = result.json()
    # The value is the key, decoded — not the "A" the JSON encoding would give.
    assert _counts_by_key(groups) == {None: 1, "A": 2, "B": 1}
    assert groups[0]["group_by"] == f"extra.{extra_field_spools.field_key}"


def test_group_by_extra_field_with_extra_filter(extra_field_spools: ExtraFixture):
    """Grouping by one extra field while filtering on another keeps both intact.

    The filter is a subquery over the same extra-field table the grouping joins, so this
    guards against the two collapsing into each other.
    """
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={
            "group_by": f"extra.{extra_field_spools.field_key}",
            f"extra.{extra_field_spools.other_field_key}": '"Workshop"',
            "filament.id": str(extra_field_spools.filament_id),
        },
    )
    result.raise_for_status()
    assert _counts_by_key(result.json()) == {None: 1, "A": 2, "B": 1}

    # A filter that matches nothing leaves no groups at all.
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={
            "group_by": f"extra.{extra_field_spools.field_key}",
            f"extra.{extra_field_spools.other_field_key}": '"Garage"',
            "filament.id": str(extra_field_spools.filament_id),
        },
    )
    result.raise_for_status()
    assert result.json() == []


def test_group_by_extra_field_scope_matches_spool_search(extra_field_spools: ExtraFixture):
    """Each group's spools can be fetched back with an exact-match filter on the same field."""
    result = httpx.get(
        f"{URL}/api/v1/spool",
        params={
            f"extra.{extra_field_spools.field_key}": '"A"',
            "filament.id": str(extra_field_spools.filament_id),
        },
    )
    result.raise_for_status()
    assert len(result.json()) == 2

    # An empty filter is how the client scopes the unset group.
    result = httpx.get(
        f"{URL}/api/v1/spool",
        params={
            f"extra.{extra_field_spools.field_key}": "",
            "filament.id": str(extra_field_spools.filament_id),
        },
    )
    result.raise_for_status()
    assert len(result.json()) == 1


def test_group_by_extra_field_unset_spellings_are_one_group(random_filament: dict[str, Any]):
    """Every way of spelling "no value" is the same group, and that group's filter returns all of it.

    A spool can carry no row for the field, a row holding JSON null, or a row holding the empty
    string that clearing a text box writes. All three read as unset, so they have to group
    together AND come back from the empty filter that scopes the group — issue #1019, where the
    dashboard counted 11 unassigned spools and then listed 3 of them.
    """
    field_key = f"printer_{uuid.uuid4().hex[:8]}"
    httpx.post(
        f"{URL}/api/v1/field/spool/{field_key}",
        json={"name": "Printer", "field_type": "text"},
    ).raise_for_status()

    filament_id = random_filament["id"]
    spool_ids: list[int] = []
    try:
        # No row for the field at all.
        result = httpx.post(f"{URL}/api/v1/spool", json={"filament_id": filament_id})
        result.raise_for_status()
        spool_ids.append(result.json()["id"])
        # A row that was set and then cleared with a null, dropping it.
        for cleared in (None, ""):
            result = httpx.post(
                f"{URL}/api/v1/spool",
                json={"filament_id": filament_id, "extra": {field_key: json.dumps("Prusa")}},
            )
            result.raise_for_status()
            spool_id = result.json()["id"]
            spool_ids.append(spool_id)
            value = None if cleared is None else json.dumps(cleared)
            httpx.patch(f"{URL}/api/v1/spool/{spool_id}", json={"extra": {field_key: value}}).raise_for_status()
        # One spool that really is assigned, as a control.
        result = httpx.post(
            f"{URL}/api/v1/spool",
            json={"filament_id": filament_id, "extra": {field_key: json.dumps("Prusa")}},
        )
        result.raise_for_status()
        spool_ids.append(result.json()["id"])

        result = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={"group_by": f"extra.{field_key}", "filament.id": str(filament_id)},
        )
        result.raise_for_status()
        # One unset group, not one per spelling — the client keys them all as "unassigned".
        assert _counts_by_key(result.json()) == {None: 3, "Prusa": 1}

        result = httpx.get(
            f"{URL}/api/v1/spool",
            params={f"extra.{field_key}": "", "filament.id": str(filament_id)},
        )
        result.raise_for_status()
        assert len(result.json()) == 3
        assert result.headers["x-total-count"] == "3"
    finally:
        for spool_id in spool_ids:
            httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()
        httpx.delete(f"{URL}/api/v1/field/spool/{field_key}").raise_for_status()


def test_group_by_location_blank_and_null_are_one_group(random_filament: dict[str, Any]):
    """A blank location groups with an absent one, the same as the extra-field case above."""
    filament_id = random_filament["id"]
    spool_ids: list[int] = []
    try:
        for payload in (
            {"filament_id": filament_id},
            {"filament_id": filament_id, "location": ""},
            {"filament_id": filament_id, "location": "Shelf A"},
        ):
            result = httpx.post(f"{URL}/api/v1/spool", json=payload)
            result.raise_for_status()
            spool_ids.append(result.json()["id"])

        result = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={"group_by": "location", "filament.id": str(filament_id)},
        )
        result.raise_for_status()
        assert _counts_by_key(result.json()) == {None: 2, "Shelf A": 1}

        result = httpx.get(f"{URL}/api/v1/spool", params={"location": "", "filament.id": str(filament_id)})
        result.raise_for_status()
        assert len(result.json()) == 2
    finally:
        for spool_id in spool_ids:
            httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()


def test_group_by_unknown_extra_field():
    """Grouping by an extra field that isn't registered is a client error."""
    result = httpx.get(f"{URL}/api/v1/spool/group", params={"group_by": "extra.does_not_exist"})
    assert result.status_code == 400


# --- include_empty: filaments with no spools -------------------------------
#
# Grouping aggregates over spools, so a filament nobody owns a spool of can never
# produce a group and simply vanishes from the list -- which reads as "in stock"
# when it means the opposite (#1092). include_empty turns the query around and
# lists it as a group of zero.


@dataclass
class EmptyFixture:
    stocked_id: int
    empty_id: int
    archived_only_id: int
    spool_ids: list[int]


@pytest.fixture(scope="module")
def empty_group_filaments(random_vendor_mod: dict[str, Any]) -> Iterable[EmptyFixture]:
    """Three filaments of one vendor: one stocked, one with only an archived spool, one with none."""
    filament_ids: list[int] = []
    for name, material in (("Stocked", "PLA"), ("Empty", "ABS"), ("ArchivedOnly", "PETG")):
        result = httpx.post(
            f"{URL}/api/v1/filament",
            json={
                "name": f"{name}-{uuid.uuid4().hex[:8]}",
                "vendor_id": random_vendor_mod["id"],
                "material": material,
                "density": 1.25,
                "diameter": 1.75,
                "weight": 1000,
            },
        )
        result.raise_for_status()
        filament_ids.append(result.json()["id"])
    stocked_id, empty_id, archived_only_id = filament_ids

    spool_ids: list[int] = []
    for payload in (
        {"filament_id": stocked_id, "remaining_weight": 1000, "location": "Shelf A"},
        {"filament_id": stocked_id, "remaining_weight": 400, "location": "Shelf B"},
        {"filament_id": archived_only_id, "remaining_weight": 900, "archived": True},
    ):
        result = httpx.post(f"{URL}/api/v1/spool", json=payload)
        result.raise_for_status()
        spool_ids.append(result.json()["id"])

    yield EmptyFixture(
        stocked_id=stocked_id,
        empty_id=empty_id,
        archived_only_id=archived_only_id,
        spool_ids=spool_ids,
    )

    for spool_id in spool_ids:
        httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()
    for filament_id in filament_ids:
        httpx.delete(f"{URL}/api/v1/filament/{filament_id}").raise_for_status()


def _group_by_key(groups: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {group["key"]: group for group in groups}


def _all_ids(fixture: EmptyFixture) -> str:
    return f"{fixture.stocked_id},{fixture.empty_id},{fixture.archived_only_id}"


def test_group_by_filament_omits_empty_by_default(empty_group_filaments: EmptyFixture):
    """Without the flag, only filaments that hold a matching spool are groups."""
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={"group_by": "filament", "filament.id": _all_ids(empty_group_filaments)},
    )
    result.raise_for_status()
    assert result.headers["x-total-count"] == "1"
    assert _group_by_key(result.json()).keys() == {str(empty_group_filaments.stocked_id)}


def test_group_by_filament_include_empty(empty_group_filaments: EmptyFixture):
    """include_empty lists the spool-less filaments too, as groups of zero."""
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={
            "group_by": "filament",
            "filament.id": _all_ids(empty_group_filaments),
            "include_empty": "true",
        },
    )
    result.raise_for_status()
    assert result.headers["x-total-count"] == "3"

    groups = _group_by_key(result.json())
    stocked = groups[str(empty_group_filaments.stocked_id)]
    assert stocked["spool_count"] == 2
    assert stocked["total_remaining_weight"] == pytest.approx(1400)

    for filament_id in (empty_group_filaments.empty_id, empty_group_filaments.archived_only_id):
        group = groups[str(filament_id)]
        assert group["group_by"] == "filament"
        assert group["spool_count"] == 0
        assert group["in_use_count"] == 0
        assert group["total_remaining_weight"] == pytest.approx(0)
        # The filament is hydrated exactly as a populated group's is, so the client can
        # draw the same header (name, colour, manufacturer) for it.
        assert group["filament"]["id"] == filament_id
        # Never used, so no timestamp -- excluded from the response rather than zeroed.
        assert "last_used" not in group


def test_include_empty_respects_allow_archived(empty_group_filaments: EmptyFixture):
    """A filament is only empty relative to the spools being counted."""
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={
            "group_by": "filament",
            "filament.id": _all_ids(empty_group_filaments),
            "include_empty": "true",
            "allow_archived": "true",
        },
    )
    result.raise_for_status()
    groups = _group_by_key(result.json())
    assert groups[str(empty_group_filaments.archived_only_id)]["spool_count"] == 1
    assert groups[str(empty_group_filaments.empty_id)]["spool_count"] == 0


def test_include_empty_applies_filament_filters(empty_group_filaments: EmptyFixture):
    """Filament-level filters select which filaments are groups, empty ones included."""
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={
            "group_by": "filament",
            "filament.id": _all_ids(empty_group_filaments),
            "filament.material": '"ABS"',
            "include_empty": "true",
        },
    )
    result.raise_for_status()
    assert result.headers["x-total-count"] == "1"
    groups = result.json()
    assert groups[0]["key"] == str(empty_group_filaments.empty_id)
    assert groups[0]["spool_count"] == 0


def test_include_empty_sorts_and_pages_over_all_groups(empty_group_filaments: EmptyFixture):
    """Empty groups take part in ordering and pagination like any other group."""
    params = {
        "group_by": "filament",
        "filament.id": _all_ids(empty_group_filaments),
        "include_empty": "true",
        "sort": "group.spool_count:desc",
    }
    result = httpx.get(f"{URL}/api/v1/spool/group", params=params)
    result.raise_for_status()
    assert [g["spool_count"] for g in result.json()] == [2, 0, 0]

    # Paging over the same ordering must partition the groups, never repeat or drop one.
    seen: list[str] = []
    for offset in (0, 2):
        page = httpx.get(f"{URL}/api/v1/spool/group", params={**params, "limit": 2, "offset": offset})
        page.raise_for_status()
        assert page.headers["x-total-count"] == "3"
        seen.extend(g["key"] for g in page.json())
    assert sorted(seen) == sorted(
        [
            str(empty_group_filaments.stocked_id),
            str(empty_group_filaments.empty_id),
            str(empty_group_filaments.archived_only_id),
        ],
    )


def test_include_empty_applies_filament_extra_field_filters():
    """A filament extra field selects empty groups too, which is a different join from the spool query.

    The spool query reaches a filament's extra fields through Spool.filament_id; this one has no
    spool to go through and matches on Filament.id directly (see apply_spool_related_extra_filters'
    link_column). A filament with no spools has to answer the filter on its own.
    """
    grade_key = f"grade_{uuid.uuid4().hex[:8]}"
    httpx.post(
        f"{URL}/api/v1/field/filament/{grade_key}",
        json={"name": "Grade", "field_type": "text"},
    ).raise_for_status()

    filament_ids: list[int] = []
    try:
        for grade in ("Premium", "Standard"):
            result = httpx.post(
                f"{URL}/api/v1/filament",
                json={
                    "name": f"Grade-{grade}-{uuid.uuid4().hex[:8]}",
                    "density": 1.25,
                    "diameter": 1.75,
                    "extra": {grade_key: json.dumps(grade)},
                },
            )
            result.raise_for_status()
            filament_ids.append(result.json()["id"])
        premium_id, _standard_id = filament_ids

        # Neither filament has a single spool, so without include_empty there is nothing at all.
        result = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={"group_by": "filament", f"filament.extra.{grade_key}": '"Premium"'},
        )
        result.raise_for_status()
        assert result.json() == []

        result = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={
                "group_by": "filament",
                f"filament.extra.{grade_key}": '"Premium"',
                "include_empty": "true",
            },
        )
        result.raise_for_status()
        assert result.headers["x-total-count"] == "1"
        group = result.json()[0]
        assert group["key"] == str(premium_id)
        assert group["spool_count"] == 0
    finally:
        for filament_id in filament_ids:
            httpx.delete(f"{URL}/api/v1/filament/{filament_id}").raise_for_status()
        httpx.delete(f"{URL}/api/v1/field/filament/{grade_key}").raise_for_status()


def test_include_empty_rejected_for_other_group_by():
    """Every axis but filament and vendor is keyed by a value read off the spools, so it has no empty groups."""
    for group_by in ("material", "location"):
        result = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={"group_by": group_by, "include_empty": "true"},
        )
        assert result.status_code == 400, group_by


def test_include_empty_rejected_with_spool_level_filters(empty_group_filaments: EmptyFixture):
    """Asking for filaments with no spools AND filtering on the spools is a contradiction.

    Answering it either way is worse than refusing: the filter would delete every empty group,
    silently making the flag a no-op, or be dropped, returning the whole catalogue as empty.
    """
    for params in (
        {"location": '"Shelf A"'},
        {"lot_nr": '"B12"'},
        {"first_used": "2024-05-01T00:00:00Z|"},
        {"last_used": "2024-05-01T00:00:00Z|"},
        {"registered": "2024-05-01T00:00:00Z|"},
    ):
        result = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={"group_by": "filament", "include_empty": "true", **params},
        )
        assert result.status_code == 400, params

    # A spool extra field is spool-level too, whatever it is called.
    field_key = f"opened_{uuid.uuid4().hex[:8]}"
    httpx.post(
        f"{URL}/api/v1/field/spool/{field_key}",
        json={"name": "Opened", "field_type": "text"},
    ).raise_for_status()
    try:
        result = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={"group_by": "filament", "include_empty": "true", f"extra.{field_key}": '"yes"'},
        )
        assert result.status_code == 400
    finally:
        httpx.delete(f"{URL}/api/v1/field/spool/{field_key}").raise_for_status()

    # Archiving is the exception: it is the default view, and a filament whose every spool is
    # archived genuinely has none to print with, so it belongs in the list as an empty group.
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={
            "group_by": "filament",
            "include_empty": "true",
            "filament.id": _all_ids(empty_group_filaments),
        },
    )
    result.raise_for_status()
    assert _group_by_key(result.json())[str(empty_group_filaments.archived_only_id)]["spool_count"] == 0


def test_group_by_ungroupable_extra_field():
    """Numeric and multi-choice fields hold no single repeatable value, so they can't be grouped by."""
    numeric_key = f"count_{uuid.uuid4().hex[:8]}"
    multi_key = f"tags_{uuid.uuid4().hex[:8]}"
    httpx.post(
        f"{URL}/api/v1/field/spool/{numeric_key}",
        json={"name": "Count", "field_type": "integer"},
    ).raise_for_status()
    httpx.post(
        f"{URL}/api/v1/field/spool/{multi_key}",
        json={"name": "Tags", "field_type": "choice", "choices": ["a", "b"], "multi_choice": True},
    ).raise_for_status()

    try:
        for key in (numeric_key, multi_key):
            result = httpx.get(f"{URL}/api/v1/spool/group", params={"group_by": f"extra.{key}"})
            assert result.status_code == 400, key
    finally:
        for key in (numeric_key, multi_key):
            httpx.delete(f"{URL}/api/v1/field/spool/{key}").raise_for_status()


# --- Vendor groups, manufacturer sorting, previews and totals -----------------------------------
# These back the client's filament and manufacturer lists: filaments paged in manufacturer sections,
# manufacturers with their filament counts, a few pips/swatches per group, and list-wide totals.


@dataclass
class VendorFixture:
    vendor_a: int  # two filaments: a1 (6 spools + 1 archived) and a2 (no spools)
    vendor_b: int  # one filament: b1 (1 spool + 1 archived)
    vendor_c: int  # no filaments at all
    a1: int
    a2: int
    b1: int
    none1: int  # filament with no manufacturer, 1 spool
    a1_spool_ids: list[int]  # non-archived, ascending
    a1_archived_spool_id: int
    b1_archived_spool_id: int
    spool_ids: list[int]

    @property
    def vendor_ids(self) -> str:
        """The three vendors, as a filter value."""
        return f"{self.vendor_a},{self.vendor_b},{self.vendor_c}"

    @property
    def filament_ids(self) -> str:
        """The four filaments, as a filter value."""
        return f"{self.a1},{self.a2},{self.b1},{self.none1}"


def _post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    result = httpx.post(f"{URL}/api/v1/{path}", json=payload)
    result.raise_for_status()
    return result.json()


def _filament(name: str, vendor_id: int | None, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    payload = {"name": name, "material": "PLA", "density": 1.25, "diameter": 1.75, "weight": 1000, **extra}
    if vendor_id is not None:
        payload["vendor_id"] = vendor_id
    return _post("filament", payload)


@pytest.fixture(scope="module")
def vendor_groups() -> Iterable[VendorFixture]:
    """Vendors A < B < C by name, with the filaments and spools described on VendorFixture."""
    tag = uuid.uuid4().hex[:8]
    vendor_ids = [_post("vendor", {"name": f"{tag}-{letter}"})["id"] for letter in "ABC"]
    vendor_a, vendor_b, vendor_c = vendor_ids
    a1 = _filament(f"{tag}-a1", vendor_a)["id"]
    a2 = _filament(f"{tag}-a2", vendor_a)["id"]
    b1 = _filament(f"{tag}-b1", vendor_b)["id"]
    none1 = _filament(f"{tag}-none", None)["id"]

    a1_spool_ids = [_post("spool", {"filament_id": a1, "remaining_weight": 500})["id"] for _ in range(6)]
    a1_archived = _post("spool", {"filament_id": a1, "remaining_weight": 1000, "archived": True})["id"]
    b1_spool = _post("spool", {"filament_id": b1, "remaining_weight": 200})["id"]
    b1_archived = _post("spool", {"filament_id": b1, "remaining_weight": 100, "archived": True})["id"]
    none_spool = _post("spool", {"filament_id": none1, "remaining_weight": 200})["id"]
    spool_ids = [*a1_spool_ids, a1_archived, b1_spool, b1_archived, none_spool]

    yield VendorFixture(
        vendor_a=vendor_a,
        vendor_b=vendor_b,
        vendor_c=vendor_c,
        a1=a1,
        a2=a2,
        b1=b1,
        none1=none1,
        a1_spool_ids=a1_spool_ids,
        a1_archived_spool_id=a1_archived,
        b1_archived_spool_id=b1_archived,
        spool_ids=spool_ids,
    )

    for spool_id in spool_ids:
        httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()
    for filament_id in (a1, a2, b1, none1):
        httpx.delete(f"{URL}/api/v1/filament/{filament_id}").raise_for_status()
    for vendor_id in vendor_ids:
        httpx.delete(f"{URL}/api/v1/vendor/{vendor_id}").raise_for_status()


def _groups(params: dict[str, Any]) -> httpx.Response:
    result = httpx.get(f"{URL}/api/v1/spool/group", params=params)
    result.raise_for_status()
    return result


def test_group_sort_vendor_name_orders_by_manufacturer_with_vendorless_last(vendor_groups: VendorFixture):
    """group.vendor_name sections filament groups by manufacturer; no manufacturer goes last, both ways."""
    f = vendor_groups
    expected = [f.a1, f.a2, f.b1, f.none1]
    params = {"group_by": "filament", "filament.id": f.filament_ids, "include_empty": "true"}
    result = _groups({**params, "sort": "group.vendor_name:asc,group.title:asc"})
    assert [int(g["key"]) for g in result.json()] == expected

    # Descending flips the manufacturers but the vendorless filament still sinks to the bottom.
    result = _groups({**params, "sort": "group.vendor_name:desc,group.title:asc"})
    assert [int(g["key"]) for g in result.json()] == [f.b1, f.a1, f.a2, f.none1]

    # Paging with the boundary between the two vendors in the middle of the page break.
    first = _groups({**params, "sort": "group.vendor_name:asc,group.title:asc", "limit": 2, "offset": 0})
    second = _groups({**params, "sort": "group.vendor_name:asc,group.title:asc", "limit": 2, "offset": 2})
    assert first.headers["x-total-count"] == "4"
    assert [int(g["key"]) for g in first.json()] == expected[:2]
    assert [int(g["key"]) for g in second.json()] == expected[2:]


def test_group_by_vendor_sorted_by_vendor_name(vendor_groups: VendorFixture):
    """The sort key is valid on the vendor axis itself too."""
    f = vendor_groups
    result = _groups(
        {
            "group_by": "vendor",
            "filament.vendor.id": f.vendor_ids,
            "include_empty": "true",
            "sort": "group.vendor_name:desc",
        },
    )
    assert [int(g["key"]) for g in result.json()] == [f.vendor_c, f.vendor_b, f.vendor_a]


def test_group_by_vendor_include_empty(vendor_groups: VendorFixture):
    """A manufacturer with no filaments is a group of zeros; filament_count counts all its filaments."""
    f = vendor_groups
    params = {"group_by": "vendor", "filament.vendor.id": f.vendor_ids}

    plain = _group_by_key(_groups(params).json())
    assert plain.keys() == {str(f.vendor_a), str(f.vendor_b)}
    # Spool-driven: only the filaments that have a matching spool count.
    assert plain[str(f.vendor_a)]["filament_count"] == 1
    assert plain[str(f.vendor_b)]["filament_count"] == 1

    result = _groups({**params, "include_empty": "true"})
    assert result.headers["x-total-count"] == "3"
    groups = _group_by_key(result.json())
    assert groups[str(f.vendor_a)]["filament_count"] == 2
    assert groups[str(f.vendor_a)]["spool_count"] == 6  # archived excluded
    assert groups[str(f.vendor_a)]["total_remaining_weight"] == pytest.approx(3000)
    assert groups[str(f.vendor_b)]["filament_count"] == 1
    empty = groups[str(f.vendor_c)]
    assert empty["spool_count"] == 0
    assert empty["in_use_count"] == 0
    assert empty["total_remaining_weight"] == 0
    assert empty["filament_count"] == 0
    assert empty["vendor"]["id"] == f.vendor_c
    assert "last_used" not in empty

    # allow_archived rides in the join, so nothing disappears and the counts grow.
    result = _groups({**params, "include_empty": "true", "allow_archived": "true"})
    groups = _group_by_key(result.json())
    assert groups[str(f.vendor_a)]["spool_count"] == 7
    assert groups[str(f.vendor_c)]["spool_count"] == 0

    # A filament-level filter applies as a WHERE: only manufacturers with a matching filament remain.
    result = _groups({**params, "include_empty": "true", "filament.id": str(f.a2)})
    groups = _group_by_key(result.json())
    assert groups.keys() == {str(f.vendor_a)}
    assert groups[str(f.vendor_a)]["filament_count"] == 1
    assert groups[str(f.vendor_a)]["spool_count"] == 0

    # The vendor-less filament's group is not listed: this mode lists manufacturers.
    result = _groups({"group_by": "vendor", "include_empty": "true", "filament.id": str(f.none1)})
    assert result.json() == []


def test_group_by_vendor_include_empty_rejections():
    """Spool-scoped filters stay a 400 for vendors, and other axes still are."""
    for params in ({"location": '"Shelf A"'}, {"lot_nr": '"B12"'}, {"registered": "2024-05-01T00:00:00Z|"}):
        result = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={"group_by": "vendor", "include_empty": "true", **params},
        )
        assert result.status_code == 400, params
    for group_by in ("material", "location"):
        result = httpx.get(f"{URL}/api/v1/spool/group", params={"group_by": group_by, "include_empty": "true"})
        assert result.status_code == 400, group_by


def test_group_by_filament_has_no_filament_count(vendor_groups: VendorFixture):
    """filament_count belongs to vendor groups only."""
    result = _groups({"group_by": "filament", "filament.id": str(vendor_groups.a1)})
    assert "filament_count" not in result.json()[0]


def test_group_preview_spools_for_filament_groups(vendor_groups: VendorFixture):
    """A filament group previews up to 5 of exactly the spools its spool_count counted, by id."""
    f = vendor_groups
    params = {"group_by": "filament", "filament.id": f"{f.a1},{f.b1},{f.a2}", "include_empty": "true"}

    assert all("spools" not in g for g in _groups(params).json())

    groups = _group_by_key(_groups({**params, "preview": "true"}).json())
    a1 = groups[str(f.a1)]
    assert a1["spool_count"] == 6
    assert [s["id"] for s in a1["spools"]] == f.a1_spool_ids[:5]
    assert a1["spools"][0] == {"id": f.a1_spool_ids[0], "remaining_weight": 500, "initial_weight": 1000}
    assert groups[str(f.a2)]["spools"] == []  # an empty group previews as empty, not as absent
    b1 = groups[str(f.b1)]
    assert [s["remaining_weight"] for s in b1["spools"]] == [200]  # archived spool excluded

    groups = _group_by_key(_groups({**params, "preview": "true", "allow_archived": "true"}).json())
    b1 = groups[str(f.b1)]
    assert b1["spool_count"] == 2
    assert [s["id"] for s in b1["spools"]][-1] == f.b1_archived_spool_id
    assert len(b1["spools"]) == b1["spool_count"]
    assert len(groups[str(f.a1)]["spools"]) == 5


def test_group_preview_spools_follow_spool_filters(vendor_groups: VendorFixture):
    """Spool-level filters reach the preview, so it never shows a spool the group did not count."""
    f = vendor_groups
    target = f.a1_spool_ids[2]
    httpx.patch(f"{URL}/api/v1/spool/{target}", json={"location": f"pv-{uuid.uuid4().hex[:8]}"}).raise_for_status()
    try:
        location = httpx.get(f"{URL}/api/v1/spool/{target}").json()["location"]
        result = _groups(
            {"group_by": "filament", "filament.id": str(f.a1), "location": f'"{location}"', "preview": "true"},
        )
        group = result.json()[0]
        assert group["spool_count"] == 1
        assert [s["id"] for s in group["spools"]] == [target]
    finally:
        httpx.patch(f"{URL}/api/v1/spool/{target}", json={"location": ""}).raise_for_status()


def test_group_preview_filaments_for_vendor_groups():
    """A vendor group previews up to 4 of its filaments, by name, with their colors."""
    tag = uuid.uuid4().hex[:8]
    vendor_id = _post("vendor", {"name": f"{tag}-many"})["id"]
    filaments = [
        _filament(
            f"{tag}-f{i}",
            vendor_id,
            **(
                {"multi_color_hexes": "FF0000,00FF00", "multi_color_direction": "coaxial"}
                if i == 0
                else {"color_hex": "0000FF"}
            ),
        )
        for i in range(5)
    ]
    # The only spool is on the LAST filament: the preview still shows the manufacturer's first four,
    # while filament_count says how many actually hold stock.
    spool_id = _post("spool", {"filament_id": filaments[4]["id"], "remaining_weight": 100})["id"]
    try:
        params = {"group_by": "vendor", "filament.vendor.id": str(vendor_id)}
        assert "filaments" not in _groups(params).json()[0]
        for extra in ({}, {"include_empty": "true"}):
            group = _groups({**params, **extra, "preview": "true"}).json()[0]
            assert [x["id"] for x in group["filaments"]] == [x["id"] for x in filaments[:4]]
            assert group["filaments"][0]["multi_color_hexes"] == "FF0000,00FF00"
            assert group["filaments"][0]["multi_color_direction"] == "coaxial"
            assert group["filaments"][1] == {"id": filaments[1]["id"], "color_hex": "0000FF"}
            assert "spools" not in group
        assert _groups({**params, "preview": "true"}).json()[0]["filament_count"] == 1
        assert _groups({**params, "preview": "true", "include_empty": "true"}).json()[0]["filament_count"] == 5
    finally:
        httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()
        for filament in filaments:
            httpx.delete(f"{URL}/api/v1/filament/{filament['id']}").raise_for_status()
        httpx.delete(f"{URL}/api/v1/vendor/{vendor_id}").raise_for_status()


def test_group_preview_ignored_for_other_axes(vendor_groups: VendorFixture):
    """Material/location groups have no members to preview."""
    for group_by in ("material", "location"):
        result = _groups({"group_by": group_by, "filament.id": vendor_groups.filament_ids, "preview": "true"})
        assert result.json()
        assert all("spools" not in g and "filaments" not in g for g in result.json())


def test_group_total_headers(vendor_groups: VendorFixture):
    """x-total-spools / x-total-remaining-weight sum every matching group, not just the page."""
    f = vendor_groups
    params = {"group_by": "filament", "filament.id": f.filament_ids}
    result = _groups({**params, "limit": 1})
    assert len(result.json()) == 1
    assert result.headers["x-total-count"] == "3"
    assert result.headers["x-total-spools"] == "8"  # 6 + 1 + 1, archived excluded
    assert float(result.headers["x-total-remaining-weight"]) == pytest.approx(3400)

    result = _groups({**params, "include_empty": "true", "limit": 1})
    assert result.headers["x-total-count"] == "4"
    assert result.headers["x-total-spools"] == "8"  # empty groups add groups, not spools
    assert float(result.headers["x-total-remaining-weight"]) == pytest.approx(3400)

    result = _groups({**params, "allow_archived": "true"})
    assert result.headers["x-total-spools"] == "10"
    assert float(result.headers["x-total-remaining-weight"]) == pytest.approx(4500)

    # No matching groups at all: zeros, not a missing header or "None".
    result = _groups({"group_by": "filament", "filament.id": "999999999"})
    assert result.headers["x-total-count"] == "0"
    assert result.headers["x-total-spools"] == "0"
    assert float(result.headers["x-total-remaining-weight"]) == 0


# --- sorting groups by filament / manufacturer columns and extra fields ----


def _group_keys(params: dict[str, str]) -> list[str]:
    result = httpx.get(f"{URL}/api/v1/spool/group", params=params)
    result.raise_for_status()
    return [group["key"] for group in result.json()]


def _post_filament(vendor_id: int | None, **fields: float | dict[str, str]) -> int:
    payload = {"name": f"Sort-{uuid.uuid4().hex[:8]}", "density": 1.25, "diameter": 1.75, "weight": 1000, **fields}
    if vendor_id is not None:
        payload["vendor_id"] = vendor_id
    result = httpx.post(f"{URL}/api/v1/filament", json=payload)
    result.raise_for_status()
    return result.json()["id"]


@dataclass
class SortFixture:
    vendor_ids: list[int]  # empty_spool_weight 300, 100, unset (no filaments)
    filament_ids: list[int]  # temps 210, 190, unset; "n" extra 10, 9, unset
    int_key: str
    vendor_key: str


@pytest.fixture(scope="module")
def sort_fixture() -> Iterable[SortFixture]:
    """Three vendors (the last without filaments) and three filaments, each with a NULL somewhere."""
    suffix = uuid.uuid4().hex[:8]
    int_key = f"n_{suffix}"
    vendor_key = f"v_{suffix}"
    httpx.post(f"{URL}/api/v1/field/filament/{int_key}", json={"name": "N", "field_type": "integer"}).raise_for_status()
    httpx.post(f"{URL}/api/v1/field/vendor/{vendor_key}", json={"name": "V", "field_type": "text"}).raise_for_status()

    vendor_ids: list[int] = []
    for name, weight, extra in (("B", 300, "zeta"), ("A", 100, "alpha"), ("C", None, None)):
        payload: dict[str, Any] = {"name": f"{name}-{suffix}"}
        if weight is not None:
            payload["empty_spool_weight"] = weight
        if extra is not None:
            payload["extra"] = {vendor_key: json.dumps(extra)}
        result = httpx.post(f"{URL}/api/v1/vendor", json=payload)
        result.raise_for_status()
        vendor_ids.append(result.json()["id"])

    filament_ids = [
        _post_filament(vendor_ids[0], settings_extruder_temp=210, extra={int_key: json.dumps(10)}),
        _post_filament(vendor_ids[1], settings_extruder_temp=190, extra={int_key: json.dumps(9)}),
        _post_filament(vendor_ids[1]),
    ]
    spool_ids = []
    for filament_id, weights in zip(filament_ids, ([500, 300], [100], []), strict=True):
        for weight in weights:
            result = httpx.post(f"{URL}/api/v1/spool", json={"filament_id": filament_id, "remaining_weight": weight})
            result.raise_for_status()
            spool_ids.append(result.json()["id"])

    yield SortFixture(vendor_ids=vendor_ids, filament_ids=filament_ids, int_key=int_key, vendor_key=vendor_key)

    for spool_id in spool_ids:
        httpx.delete(f"{URL}/api/v1/spool/{spool_id}")
    for filament_id in filament_ids:
        httpx.delete(f"{URL}/api/v1/filament/{filament_id}")
    for vendor_id in vendor_ids:
        httpx.delete(f"{URL}/api/v1/vendor/{vendor_id}")
    httpx.delete(f"{URL}/api/v1/field/filament/{int_key}")
    httpx.delete(f"{URL}/api/v1/field/vendor/{vendor_key}")


def _fil_params(fx: SortFixture, sort: str, **extra: str) -> dict[str, str]:
    return {
        "group_by": "filament",
        "filament.id": ",".join(str(i) for i in fx.filament_ids),
        "include_empty": "true",
        "sort": sort,
        **extra,
    }


def _ids(keys: list[int]) -> list[str]:
    return [str(k) for k in keys]


def test_sort_by_filament_column_nulls_last(sort_fixture: SortFixture):
    a, b, c = sort_fixture.filament_ids
    asc = _group_keys(_fil_params(sort_fixture, "filament.settings_extruder_temp:asc"))
    desc = _group_keys(_fil_params(sort_fixture, "filament.settings_extruder_temp:desc"))
    assert asc == _ids([b, a, c])
    assert desc == _ids([a, b, c])


def test_sort_by_vendor_column_for_vendor_groups(sort_fixture: SortFixture):
    v300, v100, _v_none = sort_fixture.vendor_ids
    params = {
        "group_by": "vendor",
        "include_empty": "true",
        "filament.vendor.id": ",".join(str(i) for i in sort_fixture.vendor_ids),
    }
    asc = _group_keys({**params, "sort": "filament.vendor.empty_spool_weight:asc"})
    desc = _group_keys({**params, "sort": "filament.vendor.empty_spool_weight:desc"})
    assert asc[:2] == _ids([v100, v300])
    assert desc[:2] == _ids([v300, v100])


def test_sort_by_vendor_column_includes_filamentless_vendor_last(sort_fixture: SortFixture):
    v300, v100, v_none = sort_fixture.vendor_ids
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={"group_by": "vendor", "include_empty": "true", "sort": "filament.vendor.empty_spool_weight:asc"},
    )
    result.raise_for_status()
    keys = [g["key"] for g in result.json() if g["key"] in _ids(sort_fixture.vendor_ids)]
    assert keys == _ids([v100, v300, v_none])


def test_sort_by_integer_extra_field_is_numeric(sort_fixture: SortFixture):
    a, b, c = sort_fixture.filament_ids  # 10, 9, unset
    key = f"filament.extra.{sort_fixture.int_key}"
    assert _group_keys(_fil_params(sort_fixture, f"{key}:asc")) == _ids([b, a, c])
    assert _group_keys(_fil_params(sort_fixture, f"{key}:desc")) == _ids([a, b, c])


def test_sort_by_vendor_extra_field(sort_fixture: SortFixture):
    key = f"filament.vendor.extra.{sort_fixture.vendor_key}"
    params = _fil_params(sort_fixture, f"{key}:asc")
    a, b, c = sort_fixture.filament_ids
    assert _group_keys(params) == _ids([b, c, a])  # alpha, alpha, zeta
    assert _group_keys({**params, "sort": f"{key}:desc"}) == _ids([a, b, c])


def test_group_filament_count_sort(sort_fixture: SortFixture):
    v_zeta, v_alpha, _v_none = sort_fixture.vendor_ids
    params = {
        "group_by": "vendor",
        "include_empty": "true",
        "filament.vendor.id": ",".join(str(i) for i in sort_fixture.vendor_ids),
    }
    assert _group_keys({**params, "sort": "group.filament_count:desc"})[:2] == _ids([v_alpha, v_zeta])
    # Valid on the filament axis too (each group holds one filament).
    assert len(_group_keys(_fil_params(sort_fixture, "group.filament_count:asc"))) == 3


def test_extra_field_sort_does_not_change_aggregates(sort_fixture: SortFixture):
    """The extra-field join is at most one row per entity, so sums and counts stay the same."""
    key = f"filament.extra.{sort_fixture.int_key}"
    vkey = f"filament.vendor.extra.{sort_fixture.vendor_key}"

    def aggregates(params: dict[str, str]) -> dict[str, tuple[int, float]]:
        result = httpx.get(f"{URL}/api/v1/spool/group", params=params)
        result.raise_for_status()
        return {g["key"]: (g["spool_count"], g["total_remaining_weight"]) for g in result.json()}

    ids = ",".join(str(i) for i in sort_fixture.filament_ids)
    for include_empty in ("true", "false"):
        base = {"group_by": "filament", "filament.id": ids, "include_empty": include_empty}
        plain = aggregates(base)
        assert plain[str(sort_fixture.filament_ids[0])] == (2, 800)
        assert aggregates({**base, "sort": f"{key}:asc,{vkey}:desc"}) == plain

    vendor_base = {"group_by": "vendor", "filament.vendor.id": ",".join(str(i) for i in sort_fixture.vendor_ids)}
    for include_empty in ("true", "false"):
        base = {**vendor_base, "include_empty": include_empty}
        assert aggregates({**base, "sort": f"{key}:asc,{vkey}:desc"}) == aggregates(base)


def test_unknown_extra_key_is_ignored(sort_fixture: SortFixture):
    keys = _group_keys(_fil_params(sort_fixture, "filament.extra.nope:asc,group.title:asc"))
    assert len(keys) == 3


@pytest.mark.parametrize("sort", ["location:asc", "foo:asc", "filament.nope:asc", "filament.vendor.nope:desc"])
def test_sort_by_unknown_path_is_ignored(sort_fixture: SortFixture, sort: str):
    """A sort key that doesn't resolve is ignored, as it always was: rejecting it now would break callers."""
    keys = _group_keys(_fil_params(sort_fixture, f"{sort},group.title:asc"))
    assert keys == _group_keys(_fil_params(sort_fixture, "group.title:asc"))


def test_sort_composes_vendor_name_then_field(sort_fixture: SortFixture):
    a, b, c = sort_fixture.filament_ids  # vendors B-, A-, A-
    sort = "group.vendor_name:asc,filament.settings_extruder_temp:desc,group.title:asc"
    assert _group_keys(_fil_params(sort_fixture, sort)) == _ids([b, c, a])


def test_vendor_name_sort_is_case_insensitive():
    """Manufacturer sorting compares names without case, in spool and group queries."""
    tag = uuid.uuid4().hex[:8]
    names = [f"{tag}-eBay", f"{tag}-eSun", f"{tag}-Tinmorry"]
    vendor_ids = [_post("vendor", {"name": name})["id"] for name in names]
    filament_names = [f"{tag}-eBay", f"{tag}-eSun", f"{tag}-Tinmorry"]
    filament_ids = [
        _filament(filament_name, vendor_id)["id"]
        for filament_name, vendor_id in zip(filament_names, vendor_ids, strict=True)
    ]
    locations = [f"{tag}-eBay", f"{tag}-eSun", f"{tag}-Tinmorry"]
    spool_ids = [
        _post("spool", {"filament_id": filament_id, "remaining_weight": 100, "location": location})["id"]
        for filament_id, location in zip(filament_ids, locations, strict=True)
    ]
    try:
        vendor_filter = ",".join(str(vendor_id) for vendor_id in vendor_ids)
        spools = httpx.get(
            f"{URL}/api/v1/spool",
            params={
                "filament.vendor.id": vendor_filter,
                "sort": "filament.vendor.name:asc,id:asc",
            },
        )
        spools.raise_for_status()
        assert [spool["filament"]["vendor"]["name"] for spool in spools.json()] == names

        groups = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={
                "group_by": "location",
                "filament.vendor.id": vendor_filter,
                "sort": "group.vendor_name:asc",
            },
        )
        groups.raise_for_status()
        assert [group["key"] for group in groups.json()] == locations

        title_groups = httpx.get(
            f"{URL}/api/v1/spool/group",
            params={
                "group_by": "filament",
                "filament.vendor.id": vendor_filter,
                "sort": "group.title:asc",
            },
        )
        title_groups.raise_for_status()
        assert [group["filament"]["name"] for group in title_groups.json()] == filament_names
    finally:
        for spool_id in spool_ids:
            httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()
        for filament_id in filament_ids:
            httpx.delete(f"{URL}/api/v1/filament/{filament_id}").raise_for_status()
        for vendor_id in vendor_ids:
            httpx.delete(f"{URL}/api/v1/vendor/{vendor_id}").raise_for_status()


# --- page_by=spools: pagination over the globally ordered spool stream ----------------------


@dataclass
class SpoolPageFixture:
    filament_ids: list[int]
    spool_ids: list[int]

    @property
    def id_filter(self) -> str:
        """The fixture's filament IDs as a comma-separated filter value."""
        return ",".join(str(filament_id) for filament_id in self.filament_ids)


@pytest.fixture(scope="module")
def spool_page_groups() -> Iterable[SpoolPageFixture]:
    """Three filaments with 15, 30 and 10 spools, ordered A < B < C by title."""
    tag = uuid.uuid4().hex[:8]
    filament_ids = [_filament(f"{tag}-{letter}", None)["id"] for letter in "ABC"]
    spool_ids: list[int] = []
    for filament_id, count in zip(filament_ids, (15, 30, 10), strict=True):
        spool_ids.extend(
            _post("spool", {"filament_id": filament_id, "remaining_weight": 100})["id"] for _ in range(count)
        )

    yield SpoolPageFixture(filament_ids=filament_ids, spool_ids=spool_ids)

    for spool_id in spool_ids:
        httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()
    for filament_id in filament_ids:
        httpx.delete(f"{URL}/api/v1/filament/{filament_id}").raise_for_status()


def _spool_page_params(
    fixture: SpoolPageFixture,
    *,
    limit: int | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "group_by": "filament",
        "filament.id": fixture.id_filter,
        "sort": "group.title:asc",
        "page_by": "spools",
        "offset": offset,
    }
    if limit is not None:
        params["limit"] = limit
    return params


def test_page_by_spools_splits_group_across_pages(spool_page_groups: SpoolPageFixture):
    """A group split by a page boundary reappears with its full aggregates and slice metadata."""
    f = spool_page_groups
    a, b, c = (str(filament_id) for filament_id in f.filament_ids)

    first = _groups(_spool_page_params(f, limit=20, offset=0))
    assert first.headers["x-total-count"] == "55"
    assert first.headers["x-total-spools"] == "55"
    assert float(first.headers["x-total-remaining-weight"]) == pytest.approx(5500)
    assert [(g["key"], g["spool_count"], g["page_spool_offset"], g["page_spool_count"]) for g in first.json()] == [
        (a, 15, 0, 15),
        (b, 30, 0, 5),
    ]
    assert [g["filament"]["id"] for g in first.json()] == f.filament_ids[:2]

    second = _groups(_spool_page_params(f, limit=20, offset=20))
    assert second.headers["x-total-count"] == "55"
    assert [(g["key"], g["spool_count"], g["page_spool_offset"], g["page_spool_count"]) for g in second.json()] == [
        (b, 30, 5, 20),
    ]

    third = _groups(_spool_page_params(f, limit=20, offset=40))
    assert third.headers["x-total-count"] == "55"
    assert third.headers["x-total-spools"] == "55"
    assert [(g["key"], g["spool_count"], g["page_spool_offset"], g["page_spool_count"]) for g in third.json()] == [
        (b, 30, 25, 5),
        (c, 10, 0, 10),
    ]

    # Without a limit, spools mode returns everything from the offset to the end.
    no_limit = _groups(_spool_page_params(f, offset=20))
    assert [(g["key"], g["page_spool_offset"], g["page_spool_count"]) for g in no_limit.json()] == [
        (b, 5, 25),
        (c, 0, 10),
    ]


def test_page_by_spools_partitions_every_spool_once_in_group_order(spool_page_groups: SpoolPageFixture):
    """Iterating the pages covers every spool exactly once, in group order, with no gaps or repeats."""
    f = spool_page_groups
    expected = [
        str(filament_id) for filament_id, count in zip(f.filament_ids, (15, 30, 10), strict=True) for _ in range(count)
    ]
    group_rank = {str(filament_id): index for index, filament_id in enumerate(f.filament_ids)}
    seen: list[str] = []
    limit = 7
    offset = 0
    while offset < len(expected):
        result = _groups(_spool_page_params(f, limit=limit, offset=offset))
        assert result.headers["x-total-count"] == str(len(expected))
        assert result.headers["x-total-spools"] == str(len(expected))
        page = result.json()
        assert page
        keys = [g["key"] for g in page]
        assert len(keys) == len(set(keys))
        assert [group_rank[key] for key in keys] == sorted(group_rank[key] for key in keys)
        for group in page:
            assert group["page_spool_offset"] >= 0
            assert group["page_spool_count"] > 0
            assert group["page_spool_offset"] + group["page_spool_count"] <= group["spool_count"]
            seen.extend([group["key"]] * group["page_spool_count"])
        offset += limit
    assert seen == expected


def test_page_by_groups_is_default_and_omits_slice_fields(spool_page_groups: SpoolPageFixture):
    """The default remains whole-group pagination with an unchanged response and no new fields."""
    f = spool_page_groups
    params = {
        "group_by": "filament",
        "filament.id": f.id_filter,
        "sort": "group.title:asc",
        "limit": 2,
        "offset": 0,
    }
    default = _groups(params)
    explicit = _groups({**params, "page_by": "groups"})
    assert default.json() == explicit.json()
    for header in ("x-total-count", "x-total-spools", "x-total-remaining-weight"):
        assert default.headers[header] == explicit.headers[header]
    assert default.headers["x-total-count"] == "3"
    assert default.headers["x-total-spools"] == "55"
    groups = default.json()
    assert [g["key"] for g in groups] == [str(filament_id) for filament_id in f.filament_ids[:2]]
    assert [g["spool_count"] for g in groups] == [15, 30]
    assert all("page_spool_offset" not in g and "page_spool_count" not in g for g in groups)

    # limit counts two whole groups, not two spools.
    limited = _groups({"group_by": "filament", "filament.id": f.id_filter, "limit": 2})
    assert len(limited.json()) == 2
    assert limited.headers["x-total-count"] == "3"


def test_page_by_spools_counts_empty_groups_as_one_page_unit(empty_group_filaments: EmptyFixture):
    """Empty groups take one page unit each so every one stays reachable in spools mode."""
    f = empty_group_filaments
    base = {
        "group_by": "filament",
        "filament.id": _all_ids(f),
        "include_empty": "true",
        "sort": "group.title:asc",
        "page_by": "spools",
        "limit": 1,
    }
    archived_only = str(f.archived_only_id)
    empty = str(f.empty_id)
    stocked = str(f.stocked_id)
    expected_pages = [
        (archived_only, 0, 0),
        (empty, 0, 0),
        (stocked, 0, 1),
        (stocked, 1, 1),
    ]
    for offset, (key, page_offset, page_count) in enumerate(expected_pages):
        result = _groups({**base, "offset": offset})
        assert result.headers["x-total-count"] == "4"  # 2 spools + 2 empty groups
        assert result.headers["x-total-spools"] == "2"
        assert float(result.headers["x-total-remaining-weight"]) == pytest.approx(1400)
        page = result.json()
        assert len(page) == 1
        group = page[0]
        assert (group["key"], group["page_spool_offset"], group["page_spool_count"]) == (
            key,
            page_offset,
            page_count,
        )
        assert group["spool_count"] == (2 if key == stocked else 0)

    beyond = _groups({**base, "offset": 4})
    assert beyond.json() == []
    assert beyond.headers["x-total-count"] == "4"


@pytest.mark.parametrize("page_by", ["", "spool", "GROUPS", "banana"])
def test_page_by_rejects_invalid_value(page_by: str):
    """Only groups and spools are valid page_by values; anything else is a client error."""
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={"group_by": "filament", "page_by": page_by},
    )
    assert result.status_code == 400


@pytest.mark.parametrize("sort", ["group.spool_count:asc", "filament.material:asc"])
def test_page_by_spools_tiebreak_is_deterministic(sort: str):
    """A sort that ties groups falls back to ascending group key, partitioning pages consistently."""
    tag = uuid.uuid4().hex[:8]
    # Created in C, A, B order, so creation order (IDs) differs from title order.
    filament_ids = [_filament(f"{tag}-{letter}", None)["id"] for letter in ("C", "A", "B")]
    spool_ids = [
        _post("spool", {"filament_id": filament_id, "remaining_weight": 100})["id"]
        for filament_id in filament_ids
        for _ in range(2)
    ]
    try:
        expected_order = [str(filament_id) for filament_id in filament_ids]
        params = {
            "group_by": "filament",
            "filament.id": ",".join(expected_order),
            "sort": sort,
            "page_by": "spools",
        }
        full = _groups({**params, "limit": 6})
        assert [g["key"] for g in full.json()] == expected_order
        assert [g["spool_count"] for g in full.json()] == [2, 2, 2]

        seen: list[str] = []
        for offset in (0, 3):
            first = _groups({**params, "limit": 3, "offset": offset})
            repeat = _groups({**params, "limit": 3, "offset": offset})
            assert first.json() == repeat.json()
            assert first.headers["x-total-count"] == "6"
            page = first.json()
            slices = [(g["key"], g["page_spool_offset"], g["page_spool_count"]) for g in page]
            expected_slices = (
                [(expected_order[0], 0, 2), (expected_order[1], 0, 1)]
                if offset == 0
                else [(expected_order[1], 1, 1), (expected_order[2], 0, 2)]
            )
            assert slices == expected_slices
            for group in page:
                seen.extend([group["key"]] * group["page_spool_count"])
        assert seen == [key for key in expected_order for _ in range(2)]
    finally:
        for spool_id in spool_ids:
            httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()
        for filament_id in filament_ids:
            httpx.delete(f"{URL}/api/v1/filament/{filament_id}").raise_for_status()
