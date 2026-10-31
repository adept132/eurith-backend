"""Reusable physical bands; nominal kilograms are descriptive metadata only."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator


BandSetName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class BandView(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False, from_attributes=True)
    id: UUID
    label: str = Field(min_length=1, max_length=120)
    position: int = Field(ge=0, strict=True)
    nominal_min_kg: float | None = Field(default=None, ge=0)
    nominal_max_kg: float | None = Field(default=None, ge=0)
    deleted_at: datetime | None = None

    @model_validator(mode='after')
    def nominal_range(self):
        if self.nominal_min_kg is not None and self.nominal_max_kg is not None and self.nominal_min_kg > self.nominal_max_kg:
            raise ValueError('nominal minimum exceeds maximum')
        return self


class BandSetView(BaseModel):
    model_config = ConfigDict(extra='forbid', from_attributes=True)
    id: UUID
    name: BandSetName
    ownership: Literal['personal', 'gym']
    gym_id: UUID | None = None
    revision: int
    order_revision: int
    bands: list[BandView]
    deleted_at: datetime | None = None


class BandSetPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: UUID
    name: BandSetName
    ownership: Literal['personal', 'gym']
    gym_id: UUID | None = None
    expected_revision: int = Field(default=0, ge=0, strict=True)
    bands: list[BandView]

    @model_validator(mode='after')
    def valid_members(self):
        if (self.ownership == 'gym') != (self.gym_id is not None):
            raise ValueError('gym ownership requires a gym')
        if len({b.id for b in self.bands}) != len(self.bands):
            raise ValueError('duplicate band identity')
        if sorted(b.position for b in self.bands) != list(range(len(self.bands))):
            raise ValueError('provide the complete contiguous active order')
        if any(b.deleted_at is not None for b in self.bands):
            raise ValueError('omit archived bands from the active order')
        return self


class BandAvailability(BaseModel):
    default_bring: StrictBool = False
    session_override: StrictBool | None = None
    revision: int = 0


class AvailabilityPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    default_bring: StrictBool
    expected_revision: int = Field(ge=0, strict=True)


class BandDeletePayload(BaseModel):
    expected_revision: int = Field(ge=1, strict=True)


class BandOrderPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    band_ids: list[UUID]
    expected_revision: int = Field(ge=1, strict=True)

    @model_validator(mode='after')
    def unique_order(self):
        if len(self.band_ids) != len(set(self.band_ids)):
            raise ValueError('duplicate band identity')
        return self
