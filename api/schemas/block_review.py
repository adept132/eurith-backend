"""Wire contract for the completed training block review."""
from datetime import date
from typing import Literal

from pydantic import Field

from api.schemas.analytics import AnalyticsEnvelope, DTO
from api.services.analytics.types import EffortSummary, Metric

ExerciseResult = Literal['progress', 'decline', 'stable', 'plateau', 'insufficient']
ReviewResult = Literal['progress', 'decline', 'mixed', 'stable', 'plateau', 'insufficient']
Recommendation = Literal['review_schedule', 'review_volume', 'shift_reps',
                         'review_effort', 'keep_plan', 'collect_data', 'review_exercise']


class StrengthObservation(DTO):
    workout_id: int
    date: date
    e1rm: float


class ExerciseReview(DTO):
    exercise_id: int
    name: str | None
    result: ExerciseResult
    delta_pct: float | None
    workout_ids: tuple[int, ...]
    observations: list[StrengthObservation]
    comparable_sessions: int
    excluded_sessions: int
    work_sets: int
    effort: EffortSummary
    target_rir: Metric
    limitation: Literal['insufficient_sessions', 'changed_equipment'] | None
    post_deload_delta_pct: float | None = None
    post_deload_workout_ids: tuple[int, ...] = ()
    post_deload_observations: list[StrengthObservation] = Field(default_factory=list)


class VolumeGap(DTO):
    muscle: str
    prescribed: float
    performed: float
    start_date: date
    end_date: date


class GoalSnapshot(DTO):
    version: Literal[1]
    goal_type: Literal['strength', 'bodyweight', 'body_fat', 'measurement', 'frequency']
    metric_key: str | None = None
    target_value: float | None = None
    target_reps: int | None = None
    exercise_id: int | None = None
    source: Literal['primary_goal_at_block_start', 'assigned_goal_at_block_start', 'applied_goal_plan']


class BodyChange(DTO):
    metric: str
    before: float
    after: float
    delta: float
    before_date: date
    after_date: date
    before_date_estimated: bool
    after_date_estimated: bool
    unit: Literal['kg', 'cm', 'percent']
    goal_trend: Literal['towards_target', 'away_from_target', 'unchanged', 'at_target'] | None = None


class BlockReview(AnalyticsEnvelope):
    review_version: Literal['p1-18-v1'] = 'p1-18-v1'
    block_id: int
    status: Literal['complete', 'open', 'unknown_end']
    close_reason: str | None
    result: ReviewResult = 'insufficient'
    counts: dict[ExerciseResult, int] = Field(default_factory=dict)
    exercises: list[ExerciseReview] = Field(default_factory=list)
    recommendation: Recommendation | None = None
    recommended_exercise_id: int | None = None
    collect_reason: Literal['calendar', 'strength', 'effort', 'measurements', 'trend'] | None = None
    planned_days: int | None = None
    completed_days: int | None = None
    missed_days: int | None = None
    extra_workouts: int | None = None
    calendar_complete: bool = False
    work_sets: int | None = None
    work_sets_per_7_days: float | None = None
    volume_plan_available: bool = False
    volume_gap: VolumeGap | None = None
    partial_volume_gap: VolumeGap | None = None
    deload_start: date | None = None
    deload_end: date | None = None
    goal: GoalSnapshot | None = None
    body_changes: list[BodyChange] = Field(default_factory=list)
