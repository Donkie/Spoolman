"""Filament related endpoints."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, RootModel, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from spoolman.api.v1.models import Location, Message, extra_fields_request_description
from spoolman.database import filament, spool
from spoolman.database import location as db_location
from spoolman.database.database import get_db_session
from spoolman.extra_fields import EntityType, get_extra_fields, populate_with_defaults, validate_extra_field_dict

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="",
    tags=["other"],
)

# ruff: noqa: D103


@router.get(
    "/material",
    name="Find materials",
    description="Get a list of all filament materials.",
    response_model_exclude_none=True,
    responses={
        200: {
            "description": "A list of all filament materials.",
            "content": {
                "application/json": {
                    "example": [
                        "PLA",
                        "ABS",
                        "PETG",
                    ],
                },
            },
        },
    },
)
async def find_materials(
    *,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[str]:
    return await filament.find_materials(db=db)


@router.get(
    "/article-number",
    name="Find article numbers",
    description="Get a list of all article numbers.",
    response_model_exclude_none=True,
    responses={
        200: {
            "description": "A list of all article numbers.",
            "content": {
                "application/json": {
                    "example": [
                        "123456",
                        "987654",
                    ],
                },
            },
        },
    },
)
async def find_article_numbers(
    *,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[str]:
    return await filament.find_article_numbers(db=db)


@router.get(
    "/lot-number",
    name="Find lot numbers",
    description="Get a list of all lot numbers.",
    response_model_exclude_none=True,
    responses={
        200: {
            "description": "A list of all lot numbers.",
            "content": {
                "application/json": {
                    "example": [
                        "123456",
                        "987654",
                    ],
                },
            },
        },
    },
)
async def find_lot_numbers(
    *,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[str]:
    return await spool.find_lot_numbers(db=db)


@router.get(
    "/location",
    name="Find locations",
    description=(
        "Get a list of all spool locations. "
        "Filter by extra fields with extra.<key> query parameters, using the same syntax as for the other "
        "entities; a filtered list also includes locations that have values but no spools."
    ),
    response_model_exclude_none=True,
    response_model=list[str],
    responses={
        400: {"model": Message},
        200: {
            "description": "A list of all spool locations.",
            "content": {
                "application/json": {
                    "example": [
                        "Printer 1",
                        "Printer 2",
                        "Storage Shelf A",
                    ],
                },
            },
        },
    },
)
async def find_locations(
    *,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[str] | JSONResponse:
    # Extract custom field filters from query parameters
    extra_field_filters = {}
    for key, value in request.query_params.items():
        if key.startswith("extra."):
            field_key = key[6:]  # Remove "extra." prefix
            extra_field_filters[field_key] = value

    if not extra_field_filters:
        return await spool.find_locations(db=db)

    try:
        return await db_location.find_by_extra(db, extra_field_filters)
    except ValueError as e:
        return JSONResponse(status_code=400, content=Message(message=str(e)).model_dump())


@router.get(
    "/location/{location:path}",
    name="Get location",
    description=(
        "Get the extra fields of a location. A location is identified by its name; "
        "one without any values is returned with an empty extra map."
    ),
    response_model_exclude_none=True,
)
async def get_location(
    location: str,
    *,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> Location:
    return Location(name=location, extra=await db_location.get_extra(db, location))


class RenameLocationBody(BaseModel):
    name: str | None = Field(None, description="The new name of the location.", min_length=1)
    extra: dict[str, str | None] | None = Field(
        None,
        description=extra_fields_request_description("location"),
    )

    @model_validator(mode="after")
    def require_a_change(self: "RenameLocationBody") -> "RenameLocationBody":
        """Require a new name or extra fields."""
        if self.name is None and self.extra is None:
            raise ValueError("Either name or extra must be set.")
        return self


@router.patch(
    "/location/{location:path}",
    name="Rename location",
    description=(
        "Rename a spool location and/or set its extra fields. On a rename, all spools in this location and its "
        "extra fields are moved to the new location. Returns the name of the location."
    ),
    response_model_exclude_none=True,
    response_model=RootModel[str],
    responses={400: {"model": Message}},
)
async def rename_location(
    location: str,
    *,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    body: RenameLocationBody,
) -> str | JSONResponse:
    new_name = body.name or location

    # Validated before anything is changed, so a bad value doesn't leave a half-done request.
    if body.extra:
        if len(new_name) > spool.LOCATION_MAX_LENGTH:
            message = f"A location can be at most {spool.LOCATION_MAX_LENGTH} characters."
            return JSONResponse(status_code=400, content=Message(message=message).model_dump())
        all_fields = await get_extra_fields(db, EntityType.location)
        try:
            validate_extra_field_dict(all_fields, body.extra)
        except ValueError as e:
            return JSONResponse(status_code=400, content=Message(message=str(e)).model_dump())

    if body.name is not None:
        logger.info("Renaming location %s to %s", location, body.name)
        await spool.rename_location(db=db, current_name=location, new_name=body.name)

    if body.extra:
        values = dict(body.extra)
        # A location is never created, so its first values are the moment to fill in the defaults.
        if not await db_location.get_extra(db, new_name):
            await populate_with_defaults(db, EntityType.location, values)
        await db_location.update_extra(db, new_name, values)

    return new_name
