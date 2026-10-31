"""P1-11 wire facts; never infer historical meaning from today's catalog."""
from typing import Annotated, Literal
from uuid import UUID
import re
import math
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator
from api.services.progression.params import EFFORT_TO_RIR

P111_SCHEMA_VERSION = 1
P111_RULES_VERSION = 'p1-11-v1'
P111_RECORD_RULES_VERSION = 'p1-11-records-v1'
P111_FATIGUE_MODEL_VERSION = 'p1-11-fatigue-v1'
TrackingMetric = Literal['reps', 'seconds', 'steps']
ResistanceMode = Literal['external_weight', 'bodyweight', 'added_weight', 'assistance_kg', 'band_assistance', 'band_resistance']
LoadOrder = Literal['easier', 'equal', 'harder', 'incomparable']
Nonnegative = Annotated[float, Field(ge=0, strict=True)]
Positive = Annotated[float, Field(gt=0, strict=True)]
Revision = Annotated[int, Field(ge=1, strict=True)]

class TrackingValidationError(Exception):
    def __init__(self, code: str, path: str):
        self.code, self.path = code, path
        super().__init__(f'{code}: {path}')

class DTO(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False, frozen=True)

    @model_validator(mode='wrap')
    @classmethod
    def stable_errors(cls, value, handler):
        # Paths name the wire submodel, independent of nesting or construction API.
        prefix = {
            'TrackingSetSnapshot': 'snapshot', 'TrackingProfile': 'profile',
            'TrackingTarget': 'target', 'TrackingResult': 'result',
            'TrackingLoad': 'load', 'BandSnapshot': 'band',
            'EquipmentContext': 'equipment_context', 'RegionalProfile': 'regional_profile',
            'TrackingRange': 'range',
        }.get(cls.__name__, cls.__name__)
        def field_path(path):
            return f'{prefix}.{path}' if path else prefix

        if isinstance(value, dict):
            value = dict(value)
            for key in ('schema_version','revision','order_revision','implement_count','position','actual_reps','target_rir'):
                item = value.get(key)
                if item is None:
                    continue
                if type(item) not in (int,float) or not math.isfinite(item) or int(item) != item:
                    raise TrackingValidationError('invalid_field' if key == 'schema_version' else 'invalid_number', field_path(key))
                value[key] = int(item)
        if isinstance(value, dict):
            for key in ('assignment_id','set_id','band_id','gym_profile_id','setup_id'):
                item = value.get(key)
                if item is not None and not isinstance(item, UUID) and (not isinstance(item,str) or not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', item)):
                    raise TrackingValidationError('invalid_field', field_path(key))
            if isinstance(value.get('regions'),dict) and any(type(x) not in (int,float) for x in value['regions'].values()):
                raise TrackingValidationError('invalid_field','regional_profile.regions')
        try:
            return handler(value)
        except ValidationError as exc:
            e = exc.errors()[0]
            kind = e['type']
            code = ('extra_field' if kind == 'extra_forbidden' else
                    'invalid_number' if kind in {'greater_than', 'greater_than_equal', 'less_than_equal', 'finite_number', 'int_type', 'float_type', 'int_from_float'} else 'invalid_field')
            raise TrackingValidationError(code, field_path('.'.join(map(str, e['loc'])))) from exc

class RegionalProfile(DTO):
    known: StrictBool
    regions: dict[str, Literal[0, 1]]
    source: str
    revision: Revision

class EquipmentItem(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    code: str
    count: Annotated[int, Field(ge=1, strict=True)] = 1

class EquipmentGroup(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    any_of: Annotated[tuple[EquipmentItem, ...], Field(min_length=1)]

class EquipmentRequirement(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    all_of: tuple[EquipmentGroup, ...]

class TrackingProfile(DTO):
    schema_version: Literal[1]
    metric: TrackingMetric
    load_family: Literal['external', 'bodyweight', 'band_resistance']
    allowed_modes: tuple[ResistanceMode, ...]
    weight_basis: Literal['total', 'per_implement', 'plates_only', 'body_components', 'none']
    implement_count: Annotated[int, Field(ge=1, strict=True)] | None = None
    execution_kind: Literal['dynamic', 'static', 'unknown']
    pattern_variant: str | None = None
    equipment_requirements: tuple[str, ...] | EquipmentRequirement = ()
    regional_profile: RegionalProfile
    source: str
    revision: Revision

    @model_validator(mode='after')
    def modes(self):
        families = {'external': {'external_weight'}, 'bodyweight': {'bodyweight','added_weight','assistance_kg','band_assistance'}, 'band_resistance': {'band_resistance'}}
        if not self.allowed_modes or len(set(self.allowed_modes)) != len(self.allowed_modes) or not set(self.allowed_modes) <= families[self.load_family]:
            raise TrackingValidationError('invalid_profile', 'profile.allowed_modes')
        if self.weight_basis == 'per_implement' and self.implement_count is None:
            raise TrackingValidationError('invalid_profile', 'profile.implement_count')
        return self

class BandSnapshot(DTO):
    set_id: UUID
    band_id: UUID
    order_revision: Revision
    position: Annotated[int, Field(ge=0, strict=True)]
    label: str
    nominal_min_kg: Nonnegative | None = None
    nominal_max_kg: Nonnegative | None = None

    @model_validator(mode='after')
    def nominal_range(self):
        if self.nominal_min_kg is not None and self.nominal_max_kg is not None and self.nominal_min_kg > self.nominal_max_kg:
            raise TrackingValidationError('invalid_range', 'band.nominal_max_kg')
        return self

class TrackingLoad(DTO):
    mode: ResistanceMode
    weight_kg: Nonnegative | None = None
    assistance_kg: Nonnegative | None = None
    band: BandSnapshot | None = None

    @model_validator(mode='after')
    def shape(self):
        expected = {'external_weight': (True,False,False), 'added_weight': (True,False,False), 'assistance_kg': (False,True,False), 'bodyweight': (False,False,False), 'band_assistance': (False,False,True), 'band_resistance': (False,False,True)}[self.mode]
        if (self.weight_kg is not None, self.assistance_kg is not None, self.band is not None) != expected:
            raise TrackingValidationError('invalid_load', 'load')
        return self

class TrackingRange(DTO):
    minimum: Positive
    maximum: Positive | None = None
    increment: Positive

    @model_validator(mode='after')
    def bounds(self):
        if self.maximum is not None and self.maximum < self.minimum:
            raise TrackingValidationError('invalid_range', 'range.maximum')
        return self

class TrackingTarget(DTO):
    assignment_id: UUID
    metric: TrackingMetric
    value: Positive
    load: TrackingLoad
    target_rir: Annotated[int, Field(ge=0, le=4, strict=True)]

    @model_validator(mode='after')
    def integer_target(self):
        if self.metric != 'seconds' and not self.value.is_integer():
            raise TrackingValidationError('invalid_number', 'target.value')
        return self

class TrackingResult(DTO):
    state: Literal['pending','performed','skipped']
    load: TrackingLoad | None = None
    actual_reps: Annotated[int, Field(ge=0, strict=True)] | None = None
    actual_seconds: Nonnegative | None = None
    goal_met: StrictBool | None = None
    effort_level: str | None = None
    effort_source: Literal['user','mode_default'] | None = None

    @model_validator(mode='after')
    def effort(self):
        if self.state == 'performed' and self.effort_level is None:
            raise TrackingValidationError('invalid_effort', 'result.effort_level')
        if self.effort_level is not None and self.effort_level not in EFFORT_TO_RIR:
            raise TrackingValidationError('invalid_effort', 'result.effort_level')
        if (self.effort_level is None) != (self.effort_source is None):
            raise TrackingValidationError('invalid_effort', 'result.effort_source')
        if self.effort_source == 'mode_default' and EFFORT_TO_RIR[self.effort_level] != 2:
            raise TrackingValidationError('invalid_effort', 'result.effort_level')
        if self.state != 'performed' and any(x is not None for x in (self.actual_reps,self.actual_seconds,self.goal_met,self.effort_level)):
            raise TrackingValidationError('invalid_state', 'result.state')
        return self

class EquipmentContext(DTO):
    gym_profile_id: UUID | None = None
    setup_id: UUID | None = None
    load_mode: Literal['stack','plate_loaded'] | None = None
    physical_key: Annotated[str, Field(min_length=1)]

class TrackingSetSnapshot(DTO):
    schema_version: Literal[1]
    profile: TrackingProfile
    equipment_context: EquipmentContext
    target: TrackingTarget | None = None
    result: TrackingResult

    @model_validator(mode='after')
    def semantics(self):
        p,t,r = self.profile,self.target,self.result
        if t is not None and t.metric != p.metric:
            raise TrackingValidationError('metric_mismatch', 'target.metric')
        for load in (t.load if t else None,r.load):
            if load is not None and load.mode not in p.allowed_modes:
                raise TrackingValidationError('mode_not_allowed', 'load.mode')
        if (p.metric != 'reps' and r.actual_reps is not None) or (p.metric != 'seconds' and r.actual_seconds is not None):
            raise TrackingValidationError('metric_mismatch', 'result')
        if p.metric != 'reps' and r.goal_met is not None and t is None:
            raise TrackingValidationError('target_required', 'target')
        actual = r.actual_reps if p.metric == 'reps' else r.actual_seconds
        if t is not None and actual is not None and r.goal_met is not None and r.goal_met != (actual >= t.value):
            raise TrackingValidationError('contradictory_goal_result', 'result.goal_met')
        return self

class ResolvedDose(DTO):
    value: float | None
    lower: float | None
    upper: float | None
    source: Literal['actual','credited_target','unknown','not_performed']

class GoalEvaluation(DTO):
    status: Literal['met','missed','unknown']
    reason_code: str
