"""Primitive replacement DTOs. Owner namespace comes from authorized account.

Absent pain/history entry means unknown. Explicit history null means confirmed
no compatible history; pain ok means confirmed no restriction. Fingerprinting
supports JS-safe integers, or fractions <=1e9 with six decimals. These are
fingerprint bounds, not physiological fact validation. Owner claims are untrusted.
"""
from typing import Literal, NotRequired, TypedDict, TYPE_CHECKING
from api.schemas.exercise_tracking import TrackingMetric, TrackingRange, TrackingProfile
if TYPE_CHECKING:
    from api.schemas.sync import SyncPrescriptionSnapshot
    from api.services.progression.metric_types import MetricPrescription

P116_RULES_VERSION = 'p1-16-v1'
ReplacementScope = Literal['session', 'session_and_plan', 'draft']
ContextKind = Literal['active_session', 'plan_draft', 'generator_draft']
Pain = Literal['ok', 'caution', 'limit', 'unknown']
MuscleRole = Literal['none', 'secondary', 'main', 'unknown']
History = Literal['recent', 'old', 'none', 'unknown']

class WorkingFact(TypedDict):
    execution_extra: NotRequired[bool]
    client_uuid: str
    set_type: str
    parent_client_uuid: NotRequired[str | None]
    state: Literal['pending', 'performed', 'skipped']
    has_manual_input: bool
    anomalous: bool

class LegacyRepRange(TypedDict):
    rep_min: int
    rep_max: int | None

class ReplacementSlot(TypedDict):
    volume_adapted: NotRequired[bool]
    planned_sets: int | None
    remaining_sets: int | None
    metric: TrackingMetric
    range: TrackingRange | LegacyRepRange | None
    target_rir: int | None
    inherited_scheme: str | None
    source_plan_exercise_id: int | None

class ReplacementContext(TypedDict):
    assignment_environment: NotRequired[dict]
    readiness: NotRequired[dict | None]
    readiness_checkin_uuid: NotRequired[str | None]
    rules_version: str
    owner_scope: str
    source_exercise_id: int
    source_session_exercise_uuid: NotRequired[str | None]
    context_kind: ContextKind
    slot: ReplacementSlot
    inventory_revision: str
    catalog_revision: str
    observation_revision: str
    history_revision: str
    active_facts_revision: str
    as_of: str
    completeness: list[str]
    pain_by_exercise: dict[str, Pain]
    fatigued_muscles: list[str]
    history_by_exercise: dict[str, float | None]
    history_window_days: int | None  # None: unknown-only ranking; history map must be empty.
    favorite_exercise_ids: list[int]

class ReplacementExercise(TypedDict):
    id: int
    name: NotRequired[str]
    action: NotRequired[str | None]
    vector: NotRequired[str | None]
    laterality: NotRequired[str | None]
    tracking_profile: NotRequired[TrackingProfile | None]
    muscle_roles: NotRequired[dict[str, MuscleRole] | None]
    eligible: NotRequired[bool]

class ReplacementCandidateDecision(TypedDict):
    exercise_id: int
    eligible: bool
    pain: Pain
    match_score: int
    fatigue_roles: dict[str, MuscleRole]
    history: History
    reason_codes: list[str]
    context_fingerprint: str

class ReplacementAssignment(TypedDict):
    exercise_id: int
    target_sets: int
    metric: TrackingMetric
    range: TrackingRange | LegacyRepRange | None
    target_rir: int | None
    scheme: str | None
    prescription: 'MetricPrescription | SyncPrescriptionSnapshot | None'
    basis: Literal['own_history', 'manual_required']
    completeness: list[str]
    context_fingerprint: str

class ReplacementOperation(TypedDict):
    operation_id: str
    source_session_exercise_uuid: str
    target_exercise_id: int
    assignment_revision: int
    expected_workout_version: int | None
    context_fingerprint: str
    source_plan_exercise_id: NotRequired[int | None]
    original_target_sets: int | None
    inherited_scheme: NotRequired[str | None]

class ReplacementResult(TypedDict):
    status: Literal['replaced', 'added', 'needs_add', 'conflict']
    target_session_exercise_uuid: NotRequired[str | None]
    remaining_sets: int
    session_applied: bool
    plan_status: Literal['not_requested', 'updated', 'failed', 'unavailable']
    replacement_plan_id: NotRequired[int | None]

class ReplacementPreviewRequest(TypedDict):
    draft_gym_profile_id: NotRequired[str | None]
    selection_source: NotRequired[Literal['recommended','manual']]
    readiness_checkin_uuid: NotRequired[str | None]
    source_exercise_id: int
    candidate_exercise_id: NotRequired[int | None]
    context_kind: ContextKind
    workout_uuid: NotRequired[str | None]
    source_session_exercise_uuid: NotRequired[str | None]
    draft_slot: NotRequired[ReplacementSlot | None]
    active_snapshot: NotRequired[dict | None]
    expected_context_fingerprint: NotRequired[str | None]
    context_as_of: NotRequired[str | None]

class ApplySessionReplacementRequest(ReplacementPreviewRequest):
    operation: ReplacementOperation
    assignment: ReplacementAssignment
    context: ReplacementContext
    local_revision: str
    session_id: NotRequired[int]
    session_ex_id: NotRequired[int]

from pydantic import BaseModel, ConfigDict, Field

class FullPlanSlot(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target_sets: int = Field(ge=1)
    inherited_scheme: Literal['e1rm_factor', 'double', 'fixed_increment', 'percent_1rm'] | None = None

class ReplacePlanSlotRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    plan_id: int = Field(gt=0)
    source_plan_exercise_id: int = Field(gt=0)
    candidate_id: int = Field(gt=0)
    full_slot: FullPlanSlot
    expected_revision: int = Field(ge=0)
    operation_id: str = Field(min_length=8, max_length=64)
