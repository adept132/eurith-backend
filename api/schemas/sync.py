from __future__ import annotations
from api.schemas.execution import ExecutionModeState, ExecutionExerciseState

import uuid
from api.schemas.circuit import CircuitBlock, CircuitAttempt, CircuitFact
from api.schemas.actual_numbers import ActualReps, ActualWeight
from api.schemas.analytics_context import WorkoutAnalyticsSnapshot, SetLoadSnapshot, AnomalyReview, AnalyticsMassIntent
from datetime import datetime
from decimal import Decimal
from typing import Optional

from api.schemas.warmups import WarmupGroupSnapshot, WarmupRowSnapshot
from pydantic import StrictBool, BaseModel, Field

from api.schemas.readiness import CheckinRequest
from api.schemas.gym_profiles import LoadMode
from api.schemas.workouts import (
    WorkoutSessionDetailResponse, TrackingWriteRequest,
    WorkoutSource,
    WorkoutStatus,
    WorkoutSetType,
)


class SyncSetSnapshot(TrackingWriteRequest):
    circuit_attempt_id: str | None = None
    circuit_fact: CircuitFact | None = None
    analytics_load_snapshot: SetLoadSnapshot | None = None
    anomaly_review: AnomalyReview | None = None
    """Снимок одного подхода из локального стора клиента."""
    client_uuid: str
    # Серверный id для адаптации ранее созданных (без client_uuid) строк:
    # если по client_uuid не нашли, матчим по server_id и проставляем client_uuid.
    server_id: int | None = None
    set_number: int
    set_type: WorkoutSetType = "normal"
    weight: ActualWeight | None = None
    reps: ActualReps | None = None
    # effort_level принимаем свободной строкой: набор значений на клиенте и
    # бэкенде исторически расходится ("warmup" vs "warmup_effort"), а синк не
    # место для 422 из-за расхождения справочников.
    effort_level: Optional[str] = None
    notes: str | None = None
    # Родитель (для дропсетов) задаётся клиентским uuid — разрешается в
    # серверный parent_set_id во втором проходе.
    parent_client_uuid: str | None = None
    superset_round: int | None = None
    is_completed: bool = True
    # P1-14: подход на максимум повторов — режим, ортогональный set_type.
    # НЕ bool = False: ревью, находка 1 — старый снимок (легаси-клиент или
    # клиент, который поле не знает) отправлял тело БЕЗ этого ключа, и
    # False-по-умолчанию безусловно перезаписывал уже выставленный флаг на
    # каждом синке. None отличим от явного false — см. присвоение в
    # _apply_snapshot (api/routers/sync.py), которое трогает поле только
    # когда оно реально пришло.
    is_max_reps: bool | None = None
    # Клиент выставляет true, когда пользователь подтвердил подозрительное значение.
    anomaly_confirmed: bool = False
    deleted: bool = False
    # Время последней локальной правки — клиент использует его для per-entity LWW
    # при merge после 409. Сервер только сохраняет/возвращает его.
    updated_at: datetime | None = None
    load_mode: LoadMode | None = None
    gym_profile_id: uuid.UUID | None = None
    setup_id: uuid.UUID | None = None
    load_snapshot: dict | None = None
    shown_target_snapshot: dict | None = None
    warmup_snapshot: WarmupRowSnapshot | None = None


class SyncSetPrescriptionSnapshot(BaseModel):
    """Один подход предписания — форма api.services.progression.types.SetPrescription.

    P0-06 C3: раньше prescription в SyncExerciseSnapshot был сырым `dict`,
    и всё, что клиент прислал, летело прямиком в JSONB. types.Prescription.
    from_dict() потом читал по ключу без защиты — {'foo': 1} ронял
    KeyError('scheme'), а {'sets': [{'set_number': 1}]} без rep_min ронял
    KeyError('rep_min') на каждом чтении истории для этого упражнения (в
    add_exercise_to_workout, finish_workout, /autoprogression). Одна такая
    строка, попавшая в БД, необратима: write-once не даёт её перезаписать.
    Эта модель отвергает мусор на границе синка pydantic-валидацией (422),
    а не молча кладёт его в БД.
    """
    set_number: int
    weight_kg: float | None = Field(default=None, ge=0, le=2000)
    rep_min: int
    rep_max: int | None = None
    rir: int
    kind: str = "normal"


class SyncPrescriptionSnapshot(BaseModel):
    """Снимок предписания — форма api.services.progression.types.Prescription.

    Требует наличия scheme/reason_code/rep_min у каждого подхода — те же поля,
    что types.Prescription.from_dict() читает без .get(), то есть без этой
    модели упали бы KeyError-ом при следующем чтении истории (см. докстринг
    SyncSetPrescriptionSnapshot). scheme и kind не сверяются со списком
    известных схем: from_dict() тоже их не проверяет, а разбор истории не
    обязан быть строже самого движка.
    """
    scheme: str
    sets: list[SyncSetPrescriptionSnapshot] = []
    reason_code: str
    reason_text: str = ""
    basis: dict = {}
    engine_version: int = 1
    provisional: bool = False
    volume_delta: int = 0
    volume_reason_code: str | None = None
    volume_reason_text: str | None = None


from api.schemas.tracking_configuration import TrackingConfigurationJSON
from api.services.progression.metric_types import MetricPrescription


class SyncExerciseSnapshot(BaseModel):
    skip_remaining: bool | None = None
    replacement_context: dict | None = None
    source_plan_exercise_id: int | None = None

    tracking_defaults: TrackingConfigurationJSON | None = None
    execution_state: ExecutionExerciseState | None = None
    analytics_load_defaults: SetLoadSnapshot | None = None
    """Снимок упражнения сессии со всеми подходами."""
    client_uuid: str
    server_id: int | None = None
    exercise_id: int = Field(gt=0)
    order_index: int
    superset_group: str | None = None
    notes: str | None = None
    recommended_rir: int | None = None
    recommended_weight: Decimal | None = Field(default=None, ge=0, le=2000)
    recommended_rep_min: int | None = None
    recommended_rep_max: int | None = None
    target_sets: int | None = None
    # P0-06. Write-once: сервер принимает это поле только если у него самого
    # пусто, — пользователь тренировался против того, что видел на экране.
    # P0-06 C3: типизировано SyncPrescriptionSnapshot вместо сырого dict —
    # мусор отвергается на границе с понятной 422, а не долетает до JSONB.
    prescription: MetricPrescription | SyncPrescriptionSnapshot | None = None
    # P0-11. НЕ write-once, в отличие от prescription выше: это показанная
    # по факту цель, которую внутрисессионная петля обновляет после
    # каждого подхода. Значение производное — чистая функция от
    # (предписание, факты, шаг), — поэтому last-write-wins безопасен.
    live_prescription: MetricPrescription | SyncPrescriptionSnapshot | None = None
    deleted: bool = False
    updated_at: datetime | None = None
    active_load_mode: LoadMode | None = None
    active_setup_id: uuid.UUID | None = None
    warmup_group: WarmupGroupSnapshot | None = None
    sets: list[SyncSetSnapshot] = []


class SyncWorkoutSnapshot(BaseModel):
    circuit_blocks: list[CircuitBlock] | None = None
    circuit_attempts: list[CircuitAttempt] | None = None
    replacement_operations: list[dict] = Field(default_factory=list)

    execution_state: ExecutionModeState | None = None
    analytics_snapshot: WorkoutAnalyticsSnapshot | None = None
    analytics_mass_intent: AnalyticsMassIntent | None = None
    """Полный снимок тренировки для идемпотентного upsert по client_uuid."""
    client_uuid: str
    server_id: int | None = None
    # Версия, на которой основан снимок (оптимистичная блокировка). None = клиент
    # ещё ни разу не синхронизировал эту тренировку — проверку пропускаем.
    base_version: int | None = None
    source: WorkoutSource
    status: WorkoutStatus
    split_day_id: uuid.UUID | None = None
    plan_id: int | None = None
    routine_id: int | None = None
    notes: str | None = None
    # Субъективная тяжесть сессии по шкале Борга CR10 (0-10); заполняется позже,
    # после завершения тренировки, поэтому опциональна и в снапшоте.
    session_rpe: float | None = Field(default=None, ge=0, le=10)
    volume_targets: dict | None = None
    gym_profile_id: uuid.UUID | None = None
    band_availability_overrides: dict[uuid.UUID, StrictBool] = Field(default_factory=dict)
    gym_snapshot: dict | None = None
    started_at: datetime
    paused_at: datetime | None = None
    paused_duration_seconds: int = Field(default=0, ge=0)
    finished_at: datetime | None = None
    deleted: bool = False
    exercises: list[SyncExerciseSnapshot] = []


class SyncWorkoutResponse(BaseModel):
    """Результат синка: серверное представление + карта client_uuid → server id."""
    deleted: bool = False
    # client_uuid → серверный integer id (для тренировки, упражнений и подходов)
    id_map: dict[str, int] = {}
    # Новая версия тренировки — клиент сохраняет её и пришлёт как base_version.
    sync_version: int = 0
    workout: WorkoutSessionDetailResponse | None = None


class SyncConflictResponse(BaseModel):
    """Тело 409: снимок основан на устаревшей версии.

    Клиент должен слить серверное состояние со своим (union по client_uuid,
    per-entity LWW по updated_at) и повторить пуш с новым base_version.

    Кладётся в поле detail HTTPException, поэтому на проводе выглядит как
    {"detail": {"error": "sync_conflict", "sync_version": ..., "workout": ...}}.
    """
    error: str = "sync_conflict"
    sync_version: int
    workout: WorkoutSessionDetailResponse


class SyncObservationsRequest(BaseModel):
    """Пачка наблюдений из офлайн-очереди.

    Отдельно от /sync/workouts намеренно: наблюдения append-only и
    дедуплицируются по client_uuid, они не участвуют ни в версионировании,
    ни в 409/merge (спека P0-07 §12.1).
    """

    observations: list[CheckinRequest] = []


class SyncObservationsResponse(BaseModel):
    """Итог приёма пачки: сколько записано, сколько уже было (повтор очереди)."""

    accepted: int = 0
    duplicates: int = 0


class SyncTombstoneItem(BaseModel):
    """Удалённая на другом устройстве сущность."""
    client_uuid: str
    server_id: int | None = None
    deleted_at: datetime


class SyncChangesResponse(BaseModel):
    """Дельта серверных изменений для восстановления/догона на устройстве."""
    workouts: list[WorkoutSessionDetailResponse] = []
    # str(серверный id тренировки) → её актуальная sync_version. Ключ именно id,
    # а не client_uuid: у тренировок, созданных легаси-эндпоинтами, client_uuid нет.
    versions: dict[str, int] = {}
    tombstones: list[SyncTombstoneItem] = []
    # str(exercise_id) -> предварительное предписание на следующую тренировку.
    # Едет на устройство целиком, чтобы упражнение, добавленное офлайн,
    # получило рекомендацию без обращения к сети.
    prescriptions: dict[str, dict] = {}
    # P0-07: вес прошлой сессии по упражнениям. Устройству он нужен, чтобы
    # применить субъективный потолок офлайн — без якоря ограничивать нечего.
    last_top_weights: dict[str, float] = {}
    # P1-14: личные рекорды по упражнениям. Едут из той же выборки
    # state_rows, что prescriptions и last_top_weights, — лишнего
    # запроса не появляется. Клиент считает по ним живой рекорд офлайн.
    exercise_records: dict[str, dict] = {}
    # Курсор для следующего запроса. Всегда серверное время — локальные часы
    # устройства не участвуют, иначе расхождение часов теряет изменения.
    server_time: datetime
    has_more: bool = False
