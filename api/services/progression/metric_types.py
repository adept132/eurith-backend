"""Pure metric-position input/output. Repository supplies working positions only."""
from datetime import datetime
from typing import Any, Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field
from api.schemas.exercise_tracking import (
    EquipmentContext, TrackingLoad, TrackingProfile, TrackingRange,
    TrackingSetSnapshot, TrackingTarget,
)

ReasonCode = Literal['no_basis', 'dose_up', 'load_up', 'first_miss', 'dose_down',
                     'load_down', 'effort_exceeded', 'no_available_step', 'context_changed']

class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

class BandOrder(Model):
    set_id: UUID
    revision: int
    band_ids: tuple[UUID, ...]

class MetricEquipment(Model):
    context: EquipmentContext
    # Confirmed available modes/loads, never a catalog's nominal band kg.
    loads: tuple[TrackingLoad, ...] = ()
    inventory: dict[str, Any] = Field(default_factory=dict)

class MetricPositionFact(Model):
    working_ordinal: int = Field(ge=1)
    snapshot: TrackingSetSnapshot
    at: datetime
    anomalous: bool = False

class MetricContext(Model):
    profile: TrackingProfile
    range: TrackingRange
    equipment: MetricEquipment
    history: tuple[MetricPositionFact, ...] = ()
    target_rir: int = Field(ge=0, le=4)
    working_ordinals: tuple[int, ...] = (1,)
    retained_targets: dict[int, TrackingTarget] = Field(default_factory=dict)
    orders: tuple[BandOrder, ...] = ()

class MetricSetRecommendation(Model):
    working_ordinal: int
    target: TrackingTarget | None
    reason_code: ReasonCode
    misses: int

class MetricPrescription(Model):
    schema_version: Literal[1] = 1
    scheme: Literal['metric_position'] = 'metric_position'
    rules_version: Literal['p1-11-v1'] = 'p1-11-v1'
    sets: tuple[MetricSetRecommendation, ...]
    reason_code: ReasonCode
    range: TrackingRange
    target_rir: int
