"""PATCH bodies must refuse nulls that the update code cannot apply."""

import pytest
from pydantic import ValidationError

from spoolman.api.v1.filament import FilamentUpdateParameters
from spoolman.api.v1.spool import SpoolUpdateParameters
from spoolman.api.v1.vendor import VendorUpdateParameters


@pytest.mark.parametrize(
    ("model", "field"),
    [
        (SpoolUpdateParameters, "remaining_weight"),
        (SpoolUpdateParameters, "used_weight"),
        (SpoolUpdateParameters, "extra"),
        (FilamentUpdateParameters, "extra"),
        (VendorUpdateParameters, "extra"),
    ],
)
def test_null_is_refused(model: type, field: str) -> None:
    with pytest.raises(ValidationError):
        model.model_validate({field: None})


@pytest.mark.parametrize("model", [SpoolUpdateParameters, FilamentUpdateParameters, VendorUpdateParameters])
def test_omitted_fields_are_still_allowed(model: type) -> None:
    assert model.model_validate({}).model_dump(exclude_unset=True) == {}
