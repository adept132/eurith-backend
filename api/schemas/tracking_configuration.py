"""Validated JSON configuration shared by all tracking write boundaries."""
from typing import Annotated, Literal
import re
from pydantic import BaseModel, ConfigDict, Field, AfterValidator, field_validator
from api.schemas.exercise_tracking import TrackingRange, TrackingTarget, TrackingLoad, EquipmentContext, TrackingValidationError


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class Stock(Model):
    weight: float = Field(ge=0)
    count: int = Field(ge=0, strict=True)
    unit: Literal['kg', 'lb'] = 'kg'
    code: str | None = None


class AddedLoad(Model):
    weight: float = Field(gt=0)
    unit: Literal['kg', 'lb']


class Inventory(Model):
    plate_loading: Literal['single', 'multiple'] = 'multiple'
    added_loads: list[AddedLoad] = Field(default_factory=list)
    implements: list[Stock] = Field(default_factory=list)
    plates: list[Stock] = Field(default_factory=list)
    discs: list[Stock] = Field(default_factory=list)
    load_values: list[Annotated[float, Field(ge=0)]] = Field(default_factory=list)
    step_unit: Literal['kg', 'lb'] = 'kg'
    loading_sides: Literal[1, 2] = 1


class Equipment(Model):
    context: EquipmentContext
    loads: list[TrackingLoad] = Field(default_factory=list)
    inventory: Inventory = Field(default_factory=Inventory)


class TrackingConfiguration(Model):
    schema_version: Literal[1] = 1
    rules_version: Literal['p1-11-v1'] = 'p1-11-v1'
    range: TrackingRange | None = None
    equipment: Equipment | None = None
    retained_targets: dict[int, TrackingTarget] = Field(default_factory=dict)
    # Current session-only manual reassignment; templates contain initial seeds.
    manual_targets: dict[int, TrackingTarget] = Field(default_factory=dict)

    @field_validator('retained_targets', 'manual_targets', mode='before')
    @classmethod
    def positive_ordinals(cls, value):
        if not isinstance(value, dict) or any(
            isinstance(k, bool) or not re.fullmatch(r'[1-9][0-9]*', str(k)) for k in value
        ):
            raise ValueError('working ordinals must be positive integers')
        return value


def validate_configuration(value: dict) -> dict:
    try:
        return TrackingConfiguration.model_validate(value).model_dump(mode='json', exclude_unset=True)
    except TrackingValidationError as exc:
        raise ValueError(f'{exc.code}: {exc.path}') from exc


def validate_template(value: dict) -> dict:
    value = validate_configuration(value)
    if value.get('manual_targets'):
        raise ValueError('manual_targets belongs to a current session, not a template')
    return value


TrackingConfigurationJSON = Annotated[dict, AfterValidator(validate_configuration)]
TrackingTemplateJSON = Annotated[dict, AfterValidator(validate_template)]


def template_configuration(value):
    """Saving current choices as a template makes them first-use seeds."""
    if value is None:
        return None
    value = dict(value)
    manual = value.pop('manual_targets', {})
    if manual:
        value['retained_targets'] = {**value.get('retained_targets', {}), **manual}
    return value
