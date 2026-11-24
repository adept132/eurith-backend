from __future__ import annotations
from api.schemas.tracking_configuration import TrackingConfigurationJSON
from api.schemas.exercise_tracking import TrackingSetSnapshot, TrackingProfile
from api.schemas.execution import ExecutionModeState, ExecutionExerciseState

import uuid
from api.schemas.circuit import CircuitBlock, CircuitAttempt, CircuitFact
from api.schemas.actual_numbers import ActualReps, ActualWeight
from api.schemas.analytics_context import BodyMassSnapshot, WorkoutAnalyticsSnapshot, SetLoadSnapshot, AnomalyReview, AnalyticsMassIntent
from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional, Dict, Union, List
from api.schemas.supersets import WorkoutStructureResponse
from api.services.muscle_keys import to_system_key
from api.schemas.warmups import WarmupGroupSnapshot, WarmupRowSnapshot
from pydantic import StrictBool, BaseModel, ConfigDict, Field, model_validator, field_validator
from api.schemas.gym_profiles import LoadMode


WorkoutSource = Literal["free", "split_day", "plan"]
WorkoutStatus = Literal["active", "paused", "finished"]
WorkoutSetType = Literal["normal", "warmup", "drop"]
WorkoutEntryMode = Literal["live", "manual", "screenshot_import"]

WorkoutEffortLevel = Literal[
    # Both existing client and server spellings are factual aliases, not set roles.
    "warmup",
    "warmup_effort",
    "light",
    "medium",
    "prefailure",
    "failure",
]


class ExerciseShortResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    catalog_key: str | None = None
    tracking_profile: TrackingProfile | None = None
    id: int
    name: str
    fatigue_tier: int | None = None

    category: str | None = None
    equipment_needed: Optional[List[str]] = None

    main_muscle_group: str | None = None
    secondary_muscle_groups: Optional[Union[List[str], str]] = None

    # P0-09: нормализованные системные ключи. Раньше клиент нормализовал
    # русские названия сам, тремя копиями RU_TO_EN_MAP, и каждая копия
    # расходилась со справочником по-своему. Нормализация — на бэкенде,
    # в единственном to_system_key.
    muscle_key: Optional[str] = None
    secondary_muscle_keys: List[str] = []

    @model_validator(mode="after")
    def _normalize_muscle_keys(self) -> "ExerciseShortResponse":
        self.muscle_key = to_system_key(self.main_muscle_group)

        raw_secondary = self.secondary_muscle_groups
        if isinstance(raw_secondary, str):
            items: List[str] = [s.strip() for s in raw_secondary.split(",") if s.strip()]
        else:
            items = list(raw_secondary or [])

        # P0-09 I5 (Important): to_system_key схлопывает несколько RU/EN
        # синонимов на один системный ключ — каталог вполне может нести
        # два разных сырых названия, нормализующихся в одно и то же.
        # Дедуп на бэкенде, а не у каждого потребителя по отдельности:
        # клиентский трекер суммирует += по каждому элементу списка и
        # удвоил бы вклад мышцы, тогда как measure.contribution() (сервер)
        # дедуп уже делает у СЕБЯ — расхождение клиента и сервера была
        # находкой ревью. Также исключаем главную мышцу: если каталог
        # продублировал её среди синергистов, прямой вклад уже учтён
        # через muscle_key.
        seen: set[str] = set()
        deduped: list[str] = []
        for raw in items:
            key = to_system_key(raw)
            if key is None or key == self.muscle_key or key in seen:
                continue
            seen.add(key)
            deduped.append(key)
        self.secondary_muscle_keys = deduped
        return self


class AutoprogressionResponse(BaseModel):
    rules_version: str | None = None
    has_basis: bool
    metric: Optional[Literal["e1rm", "volume"]] = None
    target_weight: float | None = None
    target_reps: int | None = None
    modified_target: float | None = None
    # P0-06: единый движок прогрессии — поподходное предписание и его обоснование.
    prescription: dict | None = None
    scheme: str | None = None
    reason_code: str | None = None
    reason_text: str | None = None


class WorkoutSessionSetResponse(BaseModel):
    circuit_attempt_id: str | None = None
    circuit_fact: CircuitFact | None = None
    performance_snapshot: TrackingSetSnapshot | None = None
    performance_revision: int = 0
    analytics_load_snapshot: SetLoadSnapshot | None = None
    anomaly_review: AnomalyReview | None = None
    model_config = ConfigDict(from_attributes=True)

    id: int
    # Клиентский ключ синхронизации. Без него offline-клиент не может сопоставить
    # серверную строку со своей локальной (у офлайн-созданных сущностей id
    # отрицательный и с серверным никогда не совпадёт) — а без сопоставления
    # невозможен ни merge после конфликта, ни защита от дублей при pull.
    client_uuid: str | None = None
    set_number: int
    set_type: WorkoutSetType
    weight: Decimal | None = None
    reps: int | None = None
    effort_level: WorkoutEffortLevel | None = None
    notes: str | None = None
    parent_set_id: int | None = None
    superset_round: int | None = None
    is_completed: bool
    # P1-14: без этого поля флаг виден только в ответе на создание подхода
    # и пропадает при любой перезагрузке — GET /workouts/active, GET по id,
    # подтверждении sync и пул-дельте.
    is_max_reps: bool = False
    # Ревью, находка 2: серверный вердикт аномальности (90 дней истории +
    # e1RM-джамп, api/services/anomaly_guard.py) — клиенту нужен именно он,
    # а не собственный checkSet по медиане текущей сессии, иначе экран и
    # rebuild_records расходятся в том, что считать «фактом» подхода.
    # Тот же урок, что у is_max_reps выше: без поля здесь вердикт был бы
    # виден только в AddWorkoutSetResponse (ответе на создание) и пропадал
    # бы при перечитывании — GET /workouts/active, GET по id, sync, pull.
    is_anomalous: bool = False
    load_mode: str | None = None
    gym_profile_id: uuid.UUID | None = None
    setup_id: uuid.UUID | None = None
    load_snapshot: dict | None = None
    shown_target_snapshot: dict | None = None
    warmup_snapshot: WarmupRowSnapshot | None = None
    updated_at: datetime


class WorkoutSessionExerciseResponse(BaseModel):
    # Read-only projection of the durable, validated replacement ledger.
    remaining_transferred: bool = False
    skip_remaining: bool | None = None
    replacement_context: dict | None = None
    source_plan_exercise_id: int | None = None

    tracking_defaults: dict | None = None
    execution_state: ExecutionExerciseState | None = None
    analytics_load_defaults: SetLoadSnapshot | None = None
    model_config = ConfigDict(from_attributes=True)

    id: int
    client_uuid: str | None = None
    order_index: int
    superset_group: str | None = None
    notes: str | None = None
    active_load_mode: str | None = None
    active_setup_id: uuid.UUID | None = None
    warmup_group: WarmupGroupSnapshot | None = None
    updated_at: datetime

    exercise: ExerciseShortResponse
    sets: list[WorkoutSessionSetResponse]

    recommended_rir: Optional[int] = None
    recommended_rep_min: Optional[int] = None
    recommended_rep_max: Optional[int] = None
    target_sets: Optional[int] = None
    # P0-06: снимок веса и поподходное предписание движка прогрессии.
    recommended_weight: Decimal | None = None
    prescription: dict | None = None

class MuscleVolumeTarget(BaseModel):
    target_sets: int
    max_session_cap: int

class ChildTombstone(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    client_uuid: str | None
    server_id: int | None
    deleted_at: datetime


class WorkoutChildTombstones(BaseModel):
    sets: list[ChildTombstone] = Field(default_factory=list)
    exercises: list[ChildTombstone] = Field(default_factory=list)


class WorkoutSessionDetailResponse(BaseModel):
    circuit_blocks: list[CircuitBlock] | None = None
    circuit_attempts: list[CircuitAttempt] | None = None
    @model_validator(mode='wrap')
    @classmethod
    def project_transferred_remainders(cls, value, handler):
        ledger = value.get('replacement_operations') if isinstance(value, dict) else getattr(value, 'replacement_operations', None)
        result = handler(value)
        if ledger is not None:
            for row in result.exercises:
                revision = (row.replacement_context or {}).get('assignment_revision', 0)
                row.remaining_transferred = any(
                    record['result']['session_applied'] and record['result']['status'] == 'added'
                    and record['operation']['source_session_exercise_uuid'] == row.client_uuid
                    and record['result']['target_session_exercise_uuid'] != row.client_uuid
                    and record['operation']['assignment_revision'] == revision + 1
                    for record in ledger.values()
                )
        return result

    import_source: str | None = None
    execution_state: ExecutionModeState | None = None
    analytics_snapshot: WorkoutAnalyticsSnapshot | None = None
    sync_version: int = 0
    child_tombstones: WorkoutChildTombstones = Field(default_factory=WorkoutChildTombstones)
    model_config = ConfigDict(from_attributes=True)

    id: int
    client_uuid: str | None = None
    source: WorkoutSource
    status: WorkoutStatus
    entry_mode: WorkoutEntryMode = "live"
    revision: int = 0
    edited_at: datetime | None = None

    split_day_id: Optional[uuid.UUID]  = None
    plan_id: int | None = None
    gym_profile_id: uuid.UUID | None = None
    band_availability_overrides: dict[uuid.UUID, StrictBool] = Field(default_factory=dict)
    gym_snapshot: dict | None = None
    # P1-13 provenance. Routine starts remain source='free'.
    routine_id: int | None = None
    calendar_day_id: int | None = None
    training_block_id: int | None = None
    app_user_periodization_id: int | None = None
    periodization_week: int | None = None
    items: list[dict] = []
    notes: str | None = None
    # Субъективная тяжесть сессии по шкале Борга CR10 (0-10).
    session_rpe: float | None = None
    volume_targets: Optional[Dict[str, MuscleVolumeTarget]] = None
    started_at: datetime
    paused_at: datetime | None = None
    paused_duration_seconds: int = Field(default=0, ge=0)
    finished_at: datetime | None = None
    updated_at: datetime

    exercises: list[WorkoutSessionExerciseResponse]


class AddWorkoutExerciseRequest(BaseModel):
    tracking_defaults: TrackingConfigurationJSON | None = None
    analytics_load_defaults: SetLoadSnapshot | None = None
    warmup_group: WarmupGroupSnapshot | None = None
    exercise_id: int = Field(gt=0)
    notes: str | None = None
    superset_group: str | None = Field(default=None, max_length=64)
    # P0-07: чек-ин физически предшествует созданию сессии (спека §6.1),
    # поэтому вердикт учитывается ОДНОЙ записью предписания и write-once
    # инвариант P0-06 §9.3 остаётся целым.
    readiness_checkin_uuid: str | None = None


class TrackingWriteRequest(BaseModel):
    performance_snapshot: TrackingSetSnapshot | None = None
    expected_performance_revision: int | None = Field(default=None, ge=0, strict=True)

    @field_validator('performance_snapshot', mode='wrap')
    @classmethod
    def validate_tracking(cls, value, handler):
        from api.schemas.exercise_tracking import TrackingValidationError
        try:
            return handler(value)
        except TrackingValidationError as error:
            raise ValueError(f'{error.code}: {error.path}') from error


class AddWorkoutSetRequest(TrackingWriteRequest):
    analytics_load_snapshot: SetLoadSnapshot | None = None
    anomaly_review: AnomalyReview | None = None
    set_type: WorkoutSetType = "normal"
    # Верхние границы — защита от переполнения Numeric(8,2), а не оценка
    # правдоподобности: ею занимается anomaly_guard.
    weight: ActualWeight | None = None
    reps: ActualReps | None = None
    effort_level: WorkoutEffortLevel | None = None
    notes: str | None = None
    parent_set_id: int | None = Field(default=None, gt=0)
    superset_round: int | None = Field(default=None, gt=0)
    # Клиент выставляет true, когда пользователь подтвердил подозрительное значение.
    anomaly_confirmed: bool = False
    # P1-14: подход на максимум повторов — режим, ортогональный set_type.
    is_max_reps: bool = False
    load_mode: LoadMode | None = None
    gym_profile_id: uuid.UUID | None = None
    setup_id: uuid.UUID | None = None
    load_snapshot: dict | None = None
    shown_target_snapshot: dict | None = None
    warmup_snapshot: WarmupRowSnapshot | None = None


class AddWorkoutSetResponse(BaseModel):
    performance_snapshot: TrackingSetSnapshot | None = None
    performance_revision: int = 0
    analytics_load_snapshot: SetLoadSnapshot | None = None
    anomaly_review: AnomalyReview | None = None
    client_uuid: str | None = None
    model_config = ConfigDict(from_attributes=True)

    id: int
    set_number: int
    set_type: WorkoutSetType
    weight: Decimal | None = None
    reps: int | None = None
    effort_level: WorkoutEffortLevel | None = None
    notes: str | None = None
    parent_set_id: int | None = None
    superset_round: int | None = None
    is_completed: bool
    is_anomalous: bool = False
    # P1-14: подход на максимум повторов — режим, ортогональный set_type.
    is_max_reps: bool = False
    load_mode: LoadMode | None = None
    gym_profile_id: uuid.UUID | None = None
    setup_id: uuid.UUID | None = None
    load_snapshot: dict | None = None
    shown_target_snapshot: dict | None = None
    warmup_snapshot: WarmupRowSnapshot | None = None
    updated_at: datetime


class UpdateWorkoutSetRequest(TrackingWriteRequest):
    analytics_load_snapshot: SetLoadSnapshot | None = None
    anomaly_review: AnomalyReview | None = None
    set_type: WorkoutSetType | None = None
    # Верхние границы — защита от переполнения Numeric(8,2), а не оценка
    # правдоподобности: ею занимается anomaly_guard.
    weight: ActualWeight | None = None
    reps: ActualReps | None = None
    effort_level: WorkoutEffortLevel | None = None
    notes: str | None = None
    parent_set_id: int | None = Field(default=None, gt=0)
    superset_round: int | None = Field(default=None, gt=0)
    is_completed: bool | None = None
    # Клиент выставляет true, когда пользователь подтвердил подозрительное значение.
    anomaly_confirmed: bool = False
    # P1-14: подход на максимум повторов — режим, ортогональный set_type.
    is_max_reps: bool | None = None
    load_mode: LoadMode | None = None
    gym_profile_id: uuid.UUID | None = None
    setup_id: uuid.UUID | None = None
    load_snapshot: dict | None = None
    shown_target_snapshot: dict | None = None
    warmup_snapshot: WarmupRowSnapshot | None = None


class RepeatWorkoutSetRequest(BaseModel):
    target_session_exercise_id: int | None = Field(default=None, gt=0)


class WorkoutFinishedExerciseSummary(BaseModel):
    tracking_defaults: dict | None = None
    analytics_load_defaults: SetLoadSnapshot | None = None
    exercise_id: int
    exercise_name: str
    sets_count: int
    total_reps: int
    total_volume: Decimal | None = None


class FinishWorkoutResponse(BaseModel):
    analytics_snapshot: WorkoutAnalyticsSnapshot | None = None
    workout_id: int
    source: WorkoutSource
    started_at: datetime
    finished_at: datetime
    duration_seconds: int

    exercises_count: int
    sets_count: int
    total_reps: int
    total_volume: Decimal | None = None

    exercises: list[WorkoutFinishedExerciseSummary]


class UpdateAnalyticsContextRequest(BaseModel):
    base_sync_version: int = Field(ge=0)
    explicit_mass: BodyMassSnapshot | None = None
    analytics_mass_intent: AnalyticsMassIntent | None = None
    load_defaults: dict[int, SetLoadSnapshot | None] | None = None

    @model_validator(mode='after')
    def validate_single_mass_source(self):
        if self.explicit_mass is not None and self.analytics_mass_intent is not None:
            raise ValueError('Choose a mass snapshot or a new weighing intent')
        return self
