"""Tests that request bodies cannot carry NaN or Infinity.

Python's JSON parser accepts these although they are not valid JSON. Stored in a float column they
cannot be serialized again, so every later read of the row, and of any list containing it, fails.
"""

import json
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from spoolman.api.v1.filament import FilamentParameters, FilamentUpdateParameters
from spoolman.api.v1.router import app
from spoolman.api.v1.spool import (
    SpoolMeasureParameters,
    SpoolParameters,
    SpoolUpdateParameters,
    SpoolUseParameters,
)
from spoolman.api.v1.vendor import VendorParameters, VendorUpdateParameters
from spoolman.database.database import get_db_session

SPOOL_FIELDS = ("price", "initial_weight", "spool_weight", "remaining_weight", "used_weight")
FILAMENT_FIELDS = ("price", "density", "diameter", "weight", "spool_weight")

# Every float field of every request model, with the other fields that model requires.
FLOAT_FIELDS = [
    *((SpoolParameters, field, {"filament_id": 1}) for field in SPOOL_FIELDS),
    *((SpoolUpdateParameters, field, {}) for field in SPOOL_FIELDS),
    (SpoolUseParameters, "use_length", {}),
    (SpoolUseParameters, "use_weight", {}),
    (SpoolMeasureParameters, "weight", {}),
    *((FilamentParameters, field, {"density": 1.24, "diameter": 1.75}) for field in FILAMENT_FIELDS),
    *((FilamentUpdateParameters, field, {}) for field in FILAMENT_FIELDS),
    (VendorParameters, "empty_spool_weight", {"name": "Vendor"}),
    (VendorUpdateParameters, "empty_spool_weight", {}),
]


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize(("model", "field", "required"), FLOAT_FIELDS)
def test_non_finite_values_are_rejected(model: type[BaseModel], field: str, required: dict, value: str):
    with pytest.raises(ValidationError) as exc_info:
        model.model_validate({**required, field: json.loads(value)})
    assert [(error["type"], error["loc"]) for error in exc_info.value.errors()] == [("finite_number", (field,))]


@pytest.mark.parametrize("value", [5.3, 1e308])
@pytest.mark.parametrize(("model", "field", "required"), FLOAT_FIELDS)
def test_finite_values_are_accepted(model: type[BaseModel], field: str, required: dict, value: float):
    assert getattr(model.model_validate({**required, field: value}), field) == value


@pytest.mark.parametrize(
    ("model", "field", "required"),
    [
        (SpoolParameters, "price", {"filament_id": 1}),
        (SpoolUseParameters, "use_weight", {}),
        (FilamentParameters, "weight", {"density": 1.24, "diameter": 1.75}),
        (VendorParameters, "empty_spool_weight", {"name": "Vendor"}),
    ],
)
def test_null_is_still_accepted(model: type[BaseModel], field: str, required: dict):
    assert getattr(model.model_validate({**required, field: None}), field) is None


@pytest.fixture
def client() -> Iterator[TestClient]:
    """Return a client for the API. Validation fails before the database would be used."""
    app.dependency_overrides[get_db_session] = lambda: None
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_response_is_a_422_that_echoes_the_value_as_a_string(client: TestClient, value: str):
    """The error repeats the input, which must not make the error response itself unserializable."""
    response = client.put(
        "/spool/1/use",
        content=f'{{"use_weight": {value}}}',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert error["type"] == "finite_number"
    assert error["loc"] == ["body", "use_weight"]
    assert error["input"] == value


def test_other_validation_errors_keep_their_format(client: TestClient):
    response = client.put("/spool/1/use", json={"use_weight": "abc"})
    assert response.status_code == 422
    assert response.json() == {
        "detail": [
            {
                "type": "float_parsing",
                "loc": ["body", "use_weight"],
                "msg": "Input should be a valid number, unable to parse string as a number",
                "input": "abc",
            },
        ],
    }


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_non_finite_color_similarity_threshold_is_rejected(client: TestClient, value: str):
    response = client.get("/filament", params={"color_similarity_threshold": value})
    assert response.status_code == 422
