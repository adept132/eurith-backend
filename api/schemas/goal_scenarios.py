"""Read-only scenario comparison contracts."""
from datetime import date as CalendarDate, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from api.services.muscle_keys import to_system_key

SetCount = Annotated[int, Field(strict=True, ge=0, le=1000)]
Duration = Annotated[int, Field(strict=True, ge=30, le=120)]
Rir = Annotated[int, Field(strict=True, ge=0, le=4)]


class ScenarioDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    split_id: UUID | None = None
    duration_minutes: Duration | None = None
    weekly_set_budget: SetCount
    manual_muscle_sets: dict[str, SetCount] = Field(default_factory=dict)
    focus_muscles: list[str] = Field(default_factory=list, max_length=2)
    target_rir: Rir | None = None

    @field_validator("manual_muscle_sets")
    @classmethod
    def validate_targets(cls, value: dict[str, int]) -> dict[str, int]:
        normalized = {to_system_key(key): sets for key, sets in value.items()}
        if None in normalized or len(normalized) != len(value):
            raise ValueError("invalid_muscle_targets")
        return normalized

    @field_validator("focus_muscles")
    @classmethod
    def validate_focus(cls, value: list[str]) -> list[str]:
        normalized = [to_system_key(key) for key in value]
        if None in normalized or len(set(normalized)) != len(value):
            raise ValueError("invalid_focus_muscles")
        return normalized

    @model_validator(mode="after")
    def check_budget(self):
        if sum(self.manual_muscle_sets.values()) > self.weekly_set_budget:
            raise ValueError("manual_targets_exceed_budget")
        return self


class ScenarioInput(ScenarioDraft):
    split_id: UUID


class ScenarioComparisonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    a: ScenarioInput
    b: ScenarioInput


class SplitOption(BaseModel):
    id: UUID
    name: str
    cycle_days: int
    training_slots: int
    sessions_per_week: float


class ScenarioContextRead(BaseModel):
    goal_id: int
    exercise_id: int | None
    exercise_name: str | None
    target_value: float
    target_reps: int | None
    unit: str | None
    start_date: CalendarDate
    timezone: str
    draft: ScenarioDraft
    sources: dict[str, Literal["plan", "profile", "default"]]
    splits: list[SplitOption]
    muscles: list[str]


class ScenarioIssue(BaseModel):
    code: str
    date: CalendarDate | None = None
    muscle: str | None = None
    requested: int | None = None
    planned: int | None = None


class ScenarioExercise(BaseModel):
    exercise_id: int
    name: str
    sets: int
    muscle: str | None
    secondary_muscles: list[str]
    fatigue_tier: int
    rep_min: int | None
    rep_max: int | None
    rir: int


class ScenarioDay(BaseModel):
    date: CalendarDate
    kind: Literal["training", "rest", "blackout", "unfilled"]
    name: str | None = None
    effort: str = "medium"
    scheduled_time: time | None = None
    duration_seconds: int = 0
    exercises: list[ScenarioExercise] = Field(default_factory=list)


class ScenarioSummary(BaseModel):
    start_date: CalendarDate
    end_date: CalendarDate
    sessions: int
    target_sessions: int
    working_sets: int
    minutes: int
    direct_sets: dict[str, int]


class ScenarioEta(BaseModel):
    nominal: CalendarDate | None = None
    calibrated: CalendarDate | None = None
    reason: str | None = None
    horizon: Literal["scenario_calendar"] = "scenario_calendar"
    calibration_factor: float | None = None


class RecoveryValue(BaseModel):
    band: Literal["fresh", "neutral", "fatigued"] | None = None
    reason: str | None = None


class RecoverySample(BaseModel):
    systemic: RecoveryValue
    muscles: dict[str, RecoveryValue]


class RecoveryDay(RecoverySample):
    date: CalendarDate
    sampled_at: datetime
    workout_at: datetime | None = None
    time_assumed: bool = False
    pre_workout: RecoverySample | None = None


class ScenarioResult(BaseModel):
    inputs: ScenarioInput
    summary: ScenarioSummary
    weekly_targets: dict[str, int]
    issues: list[ScenarioIssue]
    eta: ScenarioEta
    days: list[ScenarioDay]
    recovery: list[RecoveryDay]


class ScenarioComparisonRead(BaseModel):
    start_date: CalendarDate
    timezone: str
    eta_until: CalendarDate
    eta_delta_days: int | None = None
    eta_delta_basis: Literal["nominal", "calibrated"] | None = None
    a: ScenarioResult
    b: ScenarioResult
