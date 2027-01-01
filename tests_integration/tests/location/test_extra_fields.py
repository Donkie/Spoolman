"""Integration tests for extra fields of locations."""

import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from ..conftest import URL, assert_httpx_code, assert_httpx_success


def _url(location: str) -> str:
    return f"{URL}/api/v1/location/{quote(location, safe='')}"


def _get_extra(location: str) -> dict[str, str]:
    result = httpx.get(_url(location))
    assert_httpx_success(result)
    assert result.json()["name"] == location
    return result.json()["extra"]


def _patch(location: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.patch(_url(location), json=body)


@pytest.fixture
def text_field() -> Iterator[str]:
    """Add a text field for locations, removed afterwards together with its values."""
    result = httpx.post(f"{URL}/api/v1/field/location/tag_uid", json={"name": "Tag UID", "field_type": "text"})
    assert_httpx_success(result)
    yield "tag_uid"
    assert_httpx_success(httpx.delete(f"{URL}/api/v1/field/location/tag_uid"))


def test_location_without_values_is_empty():
    assert _get_extra("Nowhere") == {}


def test_set_get_and_clear_values(text_field: str):
    assert_httpx_success(_patch("Shelf A / top", {"extra": {text_field: json.dumps("04A1")}}))
    assert _get_extra("Shelf A / top") == {text_field: json.dumps("04A1")}

    assert_httpx_success(_patch("Shelf A / top", {"extra": {text_field: None}}))
    assert _get_extra("Shelf A / top") == {}


def test_find_locations_by_value(text_field: str):
    # The location has no spools: it must still be found.
    assert_httpx_success(_patch("Empty shelf", {"extra": {text_field: json.dumps("04B2")}}))

    result = httpx.get(f"{URL}/api/v1/location", params={f"extra.{text_field}": '"04B2"'})
    assert_httpx_success(result)
    assert result.json() == ["Empty shelf"]

    result = httpx.get(f"{URL}/api/v1/location", params={f"extra.{text_field}": '"nothing"'})
    assert_httpx_success(result)
    assert result.json() == []

    result = httpx.get(f"{URL}/api/v1/field/location/{text_field}/values")
    assert_httpx_success(result)
    assert result.json() == ["04B2"]


def test_rename_moves_values(text_field: str):
    assert_httpx_success(_patch("Old name", {"extra": {text_field: json.dumps("04C3")}}))

    result = _patch("Old name", {"name": "New name"})
    assert_httpx_success(result)
    assert result.json() == "New name"
    assert _get_extra("Old name") == {}
    assert _get_extra("New name") == {text_field: json.dumps("04C3")}


def test_rename_by_case_only_keeps_values(text_field: str):
    assert_httpx_success(_patch("drybox", {"extra": {text_field: json.dumps("04D4")}}))
    assert_httpx_success(_patch("drybox", {"name": "Drybox"}))
    assert _get_extra("Drybox") == {text_field: json.dumps("04D4")}


def test_rename_through_spool_field_endpoint_moves_values(text_field: str):
    assert_httpx_success(_patch("Board card", {"extra": {text_field: json.dumps("04E5")}}))

    result = httpx.patch(f"{URL}/api/v1/spool/field/location", json={"value": "Board card", "new_value": "Card"})
    assert_httpx_success(result)
    assert _get_extra("Card") == {text_field: json.dumps("04E5")}


def test_default_value_is_set_with_the_first_values(text_field: str):
    result = httpx.post(
        f"{URL}/api/v1/field/location/slots",
        json={"name": "Slots", "field_type": "integer", "default_value": json.dumps(4)},
    )
    assert_httpx_success(result)
    try:
        assert_httpx_success(_patch("Rack", {"extra": {text_field: json.dumps("04F6")}}))
        assert _get_extra("Rack") == {text_field: json.dumps("04F6"), "slots": json.dumps(4)}
    finally:
        assert_httpx_success(httpx.delete(f"{URL}/api/v1/field/location/slots"))


def test_deleting_the_field_removes_the_values():
    result = httpx.post(f"{URL}/api/v1/field/location/note", json={"name": "Note", "field_type": "text"})
    assert_httpx_success(result)
    assert_httpx_success(_patch("Box", {"extra": {"note": json.dumps("x")}}))
    assert_httpx_success(httpx.delete(f"{URL}/api/v1/field/location/note"))
    assert _get_extra("Box") == {}


def test_invalid_requests(text_field: str):
    assert_httpx_code(_patch("Box", {"extra": {"unknown": json.dumps("x")}}), 400)
    assert_httpx_code(_patch("Box", {"extra": {text_field: json.dumps(1)}}), 400)
    assert_httpx_code(_patch("x" * 65, {"extra": {text_field: json.dumps("x")}}), 400)
    assert_httpx_code(_patch("Box", {}), 422)
