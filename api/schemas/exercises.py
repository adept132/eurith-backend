from __future__ import annotations
from api.schemas.exercise_tracking import TrackingSetSnapshot, TrackingProfile, TrackingValidationError
from datetime import datetime, date
from uuid import UUID
from typing import Optional, List, Literal

ExercisePreferenceValue = Literal["favorite", "disliked"]

from pydantic import BaseModel, Field, model_validator, field_validator
from api.schemas.warmups import WarmupGroupSnapshot, WarmupRowSnapshot


class ReplacementSlotRequest(BaseModel):
    volume_adapted: bool = False
    planned_sets: int | None = Field(default=None, ge=0, le=1000)
    remaining_sets: int | None = Field(default=None, ge=0, le=1000)
    metric: Literal['reps','seconds','steps'] = 'reps'
    range: dict | None = None
    target_rir: int | None = Field(default=None, ge=0, le=4)
    inherited_scheme: str | None = None
    source_plan_exercise_id: int | None = None


class AcceptedReplacementStructure(BaseModel):
    model_config = {'extra': 'forbid'}
    metric: Literal['reps', 'seconds', 'steps']
    range: dict
    target_rir: int = Field(ge=0, le=4, strict=True)

    @field_validator('range')
    @classmethod
    def validate_range(cls, value):
        from api.schemas.exercise_tracking import TrackingRange
        try:
            return TrackingRange.model_validate(value).model_dump(mode='json')
        except (TrackingValidationError, ValueError) as exc:
            raise ValueError('Invalid replacement range') from exc

    @model_validator(mode='after')
    def integral_count_range(self):
        if self.metric in ('reps', 'steps') and any(value is not None and value != int(value) for value in self.range.values()):
            raise ValueError('Count metric ranges require integral bounds and increment')
        return self


class ReplacementPreviewRequest(BaseModel):
    draft_gym_profile_id: UUID | None = None
    accepted_structure: AcceptedReplacementStructure | None = None
    selection_source: Literal['recommended','manual'] = 'recommended'
    readiness_checkin_uuid: str | None = Field(default=None, max_length=64)
    source_exercise_id: int = Field(gt=0)
    candidate_exercise_id: int | None = Field(default=None, gt=0)
    context_kind: Literal['active_session','plan_draft','generator_draft']
    workout_uuid: str | None = None
    source_session_exercise_uuid: str | None = None
    draft_slot: ReplacementSlotRequest | None = None
    active_snapshot: dict | None = None
    expected_context_fingerprint: str | None = None
    context_as_of: datetime | None = None

    @field_validator('active_snapshot')
    @classmethod
    def validate_active_snapshot(cls,value):
        if value is not None:
            from api.schemas.sync import SyncWorkoutSnapshot
            return SyncWorkoutSnapshot.model_validate(value).model_dump(mode='json')
        return value


class ReplacementCandidatesResponse(BaseModel):
    context: dict
    candidates: list[dict]
    completeness: list[str]
    fatigue_evidence: dict | None = None


class ExerciseListItemResponse(BaseModel):
    catalog_key: str | None = None
    tracking_profile: TrackingProfile | None = None
    id: int
    name: str
    category: str
    main_muscle_group: str
    secondary_muscle_groups: list[str] = []
    difficulty: str
    equipment_needed: list[str]
    fatigue_tier: int
    source: str
    image_url: str | None = None  # Миниатюра техники (первое фото), абсолютный URL
    image_approx: bool = False  # True — фото родственника (техника примерная)


    preference: ExercisePreferenceValue | None = None


class ExerciseDetailResponse(BaseModel):
    catalog_key: str | None = None
    tracking_profile: TrackingProfile | None = None
    id: int
    name: str
    category: str
    main_muscle_group: str
    secondary_muscle_groups: list[str]
    equipment_needed: list[str]
    difficulty: str
    description: str | None = None
    source: str | None = None
    video_url: str | None = None
    image_difference_notes: dict[str, str] | None = None
    image_difference_note: str | None = None
    media_revision: int | None = None
    media_attribution: str | None = None
    image_urls: list[str] = []  # Абсолютные URL картинок техники (start/end)
    image_approx: bool = False  # True — картинка родственника (техника примерная)
    note: str | None = None  # Личная заметка текущего пользователя


    preference: ExercisePreferenceValue | None = None


class ExercisePreferenceRequest(BaseModel):
    preference: ExercisePreferenceValue


class ExercisePreferenceResponse(BaseModel):
    exercise_id: int
    exercise_name: str
    preference: ExercisePreferenceValue


class ExerciseNoteRequest(BaseModel):
    note: str


class ExerciseNoteResponse(BaseModel):
    note: str


class ExerciseHistoryItemResponse(BaseModel):
    workout_id: int
    finished_at: datetime
    source: str
    sets_count: int
    total_reps: int
    total_volume: float


class ExerciseHistoryWorkoutSetResponse(BaseModel):
    performance_snapshot: TrackingSetSnapshot | None = None
    performance_revision: int = 0
    id: int
    workout_session_exercise_id: int | None = None
    client_uuid: str | None = None
    warmup_snapshot: WarmupRowSnapshot | None = None
    set_number: int
    set_type: str
    weight: float | None = None
    reps: int | None = None
    notes: str | None = None
    is_completed: bool
    parent_set_id: int | None = None
    effort_level: str | None = None
    load_mode: str | None = None
    gym_profile_id: str | None = None
    gym_name: str | None = None
    setup_id: str | None = None
    weight_basis: str | None = None
    load_snapshot: dict | None = None


class ExerciseHistoryWarmupGroupResponse(BaseModel):
    workout_session_exercise_id: int
    client_uuid: str | None = None
    warmup_group: WarmupGroupSnapshot


class ExerciseHistoryWorkoutDetailResponse(BaseModel):
    workout_id: int
    finished_at: datetime | None = None
    source: str
    exercise_id: int
    exercise_name: str
    sets_count: int
    total_reps: int
    total_volume: float
    sets: list[ExerciseHistoryWorkoutSetResponse]
    warmup_groups: list[ExerciseHistoryWarmupGroupResponse] = Field(default_factory=list)

class ExerciseLastPerformanceResponse(BaseModel):
    workout_id: int
    finished_at: datetime | None = None
    source: str
    exercise_id: int
    exercise_name: str
    sets: list[ExerciseHistoryWorkoutSetResponse]

class ExerciseType(str):
    BASE = "base"
    ISOLATION = "isolation"


class EquipmentFilter(str):
    FREE = "free"
    MACHINE = "machine"


class ExercisePersonalAlias(BaseModel):
    source: Literal["strong", "hevy", "fitbod", "table", "notes"]
    external_name: str


class ExerciseSearchItem(BaseModel):
    action: str | None = None
    vector: str | None = None
    laterality: str | None = None
    catalog_key: str | None = None
    tracking_profile: TrackingProfile | None = None
    id: int
    name: str
    main_muscle_group: str
    secondary_muscle_groups: Optional[List[str]] = []
    category: str
    fatigue_tier: int = 2
    equipment_needed: Optional[List[str]] = None
    source: str
    image_url: str | None = None  # Миниатюра техники (первое фото), абсолютный URL
    image_approx: bool = False  # True — фото родственника (техника примерная)
    aliases: list[str] = Field(default_factory=list)
    personal_aliases: list[ExercisePersonalAlias] = Field(default_factory=list)


    preference: ExercisePreferenceValue | None = None


class MuscleGroupItem(BaseModel):
    name: str
    count: int


class LastWorkoutExerciseItem(BaseModel):
    exercise_id: int
    name: str
    main_muscle_group: str | None = None
    category: str | None = None
    tracking_profile: TrackingProfile | None = None
    source: str | None = None
    equipment_needed: list[str] | None = None
    secondary_muscle_groups: list[str] | None = None


class LastWorkoutResponse(BaseModel):
    exercises: List[LastWorkoutExerciseItem]

class ExerciseAlternativeResponse(BaseModel):
    source: str
    exercise_source: Literal["user", "global"]
    tracking_profile: dict | None = None
    action: str | None = None
    vector: str | None = None
    laterality: str | None = None
    matched_features: List[str] = []
    id: int
    name: str
    main_muscle_group: str
    equipment_needed: List[str]
    fatigue_tier: int
    secondary_muscle_groups: List[str] = []
    match_score: int  # <-- Сюда бэкенд положит баллы совпадения
    # Причины совпадения для UI: почему это хорошая замена. Ключи из фикс.
    # набора: "pattern" (тот же паттерн), "direction" (то же направление),
    # "equipment" (пересекается оборудование). Мышца всегда совпадает (жёсткий
    # фильтр) — её фронт показывает из main_muscle_group.
    match_reasons: List[str] = []

    preference: ExercisePreferenceValue | None = None

    class Config:
        from_attributes = True

class ReplaceExerciseRequest(BaseModel):
    contextual: dict | None = None
    new_exercise_id: int
    # Если тренировка привязана к плану и update_plan=True,
    # заменяем упражнение не только в сессии, но и в самом плане (WorkoutPlanExercise).
    update_plan: bool = False

class HistorySetResponse(BaseModel):
    weight: float
    reps: int

# 2. Обновляем твою текущую модель точки графика
class ExerciseHistoryPoint(BaseModel): # У тебя она может называться немного иначе
    date: str
    e1rm: float
    volume: float
    best_set_str: str
    sets: Optional[List[HistorySetResponse]] = None # <-- ВОТ ОНО

# 3. Сама схема ответа остается такой же, просто внутри нее теперь обновленный массив history
class ExerciseFullHistoryResponse(BaseModel):
    exercise_id: int
    name: str
    category: str
    main_muscle_group: str
    history: List[ExerciseHistoryPoint]

class CustomExerciseCreate(BaseModel):
    tracking_profile: TrackingProfile | None = None

    @field_validator('tracking_profile', mode='before')
    @classmethod
    def validate_profile(cls, value):
        if value is None:
            return None
        try:
            return TrackingProfile.model_validate(value)
        except TrackingValidationError as exc:
            raise ValueError(str(exc)) from exc
    name: str = Field(..., min_length=2, max_length=200)
    main_muscle_group: str
    secondary_muscle_groups: Optional[List[str]] = []
    equipment_needed: Optional[List[str]] = []
    description: Optional[str] = None
    # Идемпотентный ключ offline-создания (дедуп повтора).
    client_uuid: Optional[str] = None

    @model_validator(mode='after')
    def explicit_carry_count(self):
        profile = self.tracking_profile
        if profile is None:
            return self
        if (profile.metric == 'steps' and profile.load_family == 'external'
                and profile.weight_basis != 'plates_only' and profile.implement_count is None):
            raise ValueError('implement_count is required for custom loaded steps')
        if (profile.metric == 'steps' and profile.load_family == 'external'
                and profile.weight_basis not in {'per_implement', 'plates_only'}):
            raise ValueError('custom carries require per_implement weight basis; sleds require plates_only')
        return self


class ExerciseClassifyRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=200)


class ExerciseClassifyResponse(BaseModel):
    tracking_profile_suggestion: TrackingProfile | None = None
    # Предложение для авто-заполнения (поля редактируемые на клиенте).
    main_muscle_group: str | None = None
    secondary_muscle_groups: List[str] = []
    equipment_needed: List[str] = []
    confidence: float = 0.0  # 0..1 — насколько уверенно (низкое => «проверьте»)
    source: str = "knn"  # knn | fallback | empty
