"""Tests for sort parameter parsing.

Each list endpoint used to parse `sort` inline with a bare `split(":")`, so a malformed value
raised an unhandled exception and surfaced as a 500.
"""

import pytest
import sqlalchemy

from spoolman.database import models
from spoolman.database.extra_field_query import extra_field_sort_expr
from spoolman.database.utils import (
    SortOrder,
    case_insensitive_sort_expr,
    parse_nested_field,
    parse_sort,
)
from spoolman.extra_field_registry import ExtraFieldType


def test_none_yields_no_sort():
    assert parse_sort(None) == {}


def test_empty_string_yields_no_sort():
    assert parse_sort("") == {}


def test_single_field():
    assert parse_sort("name:asc") == {"name": SortOrder.ASC}


def test_direction_is_case_insensitive():
    assert parse_sort("name:DESC") == {"name": SortOrder.DESC}


def test_multiple_fields_keep_their_directions():
    assert parse_sort("name:asc,id:desc") == {"name": SortOrder.ASC, "id": SortOrder.DESC}


def test_nested_field():
    assert parse_sort("filament.material:asc") == {"filament.material": SortOrder.ASC}


def test_surrounding_whitespace_is_tolerated():
    assert parse_sort(" name:asc , id:desc ") == {"name": SortOrder.ASC, "id": SortOrder.DESC}


def test_missing_direction_is_rejected():
    """`?sort=name` raised "not enough values to unpack (expected 2, got 1)"."""
    with pytest.raises(ValueError, match="expected the form"):
        parse_sort("name")


def test_unknown_direction_is_rejected():
    """`?sort=name:sideways` raised a KeyError from SortOrder[...]."""
    with pytest.raises(ValueError, match="Invalid sort direction"):
        parse_sort("name:sideways")


def test_missing_field_name_is_rejected():
    with pytest.raises(ValueError, match="no field name"):
        parse_sort(":asc")


def test_one_bad_entry_rejects_the_whole_parameter():
    with pytest.raises(ValueError, match="expected the form"):
        parse_sort("name:asc,id")


def test_mapped_column_resolves():
    assert parse_nested_field(models.Spool, "id") is models.Spool.id


def test_relationship_traversal_still_works():
    assert parse_nested_field(models.Spool, "filament.name") is models.Filament.name
    assert parse_nested_field(models.Filament, "vendor.name") is models.Vendor.name


@pytest.mark.parametrize(
    "field",
    [
        models.Vendor.name,
        models.Vendor.comment,
        models.Vendor.external_id,
        models.Filament.name,
        models.Filament.material,
        models.Filament.article_number,
        models.Filament.comment,
        models.Filament.color_hex,
        models.Filament.multi_color_hexes,
        models.Filament.multi_color_direction,
        models.Filament.external_id,
        models.Spool.location,
        models.Spool.lot_nr,
        models.Spool.comment,
    ],
)
def test_text_sort_expression_is_case_insensitive(field: sqlalchemy.ColumnElement):
    assert case_insensitive_sort_expr(field).compare(sqlalchemy.func.lower(field))


def test_numeric_sort_expression_is_unchanged():
    assert case_insensitive_sort_expr(models.Spool.id) is models.Spool.id


def test_forced_text_sort_expression_is_case_insensitive():
    value = sqlalchemy.column("value")
    assert case_insensitive_sort_expr(value, force_text=True).compare(sqlalchemy.func.lower(value))


@pytest.mark.parametrize("field_type", [ExtraFieldType.text, ExtraFieldType.choice])
def test_text_extra_field_sort_expression_is_case_insensitive(field_type: ExtraFieldType):
    value = sqlalchemy.column("value")
    assert extra_field_sort_expr(value, field_type).compare(sqlalchemy.func.lower(value))


def test_numeric_extra_field_sort_expression_is_numeric():
    value = sqlalchemy.literal("1", type_=sqlalchemy.String())
    assert extra_field_sort_expr(value, ExtraFieldType.integer).compare(sqlalchemy.cast(value, sqlalchemy.Integer))


@pytest.mark.parametrize("field", ["metadata", "registry", "awaitable_attrs"])
def test_non_column_attributes_are_rejected(field: str):
    """`?sort=metadata:asc` reached order_by() and raised 'MetaData' has no attribute 'asc'."""
    with pytest.raises(ValueError, match="is not a valid field"):
        parse_nested_field(models.Spool, field)


def test_relationship_without_a_nested_field_is_rejected():
    with pytest.raises(ValueError, match="No field specified"):
        parse_nested_field(models.Spool, "filament")


def test_unknown_field_is_rejected():
    with pytest.raises(ValueError, match="is not a valid field"):
        parse_nested_field(models.Spool, "nonsense")


def test_nested_field_on_a_plain_column_is_rejected():
    with pytest.raises(ValueError, match="does not have any nested fields"):
        parse_nested_field(models.Spool, "id.something")
