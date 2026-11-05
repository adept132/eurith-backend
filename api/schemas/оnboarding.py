from api.schemas.execution import ExecutionSettings
from pydantic import BaseModel, Field, field_validator, root_validator
from typing import Any, List, Literal, Dict, Optional

from api.schemas.warmups import WarmupDefaultsPatch
from api.schemas.rest_timer import RestTimerPolicyPatch


class OnboardingWidgetRequest(BaseModel):
    gender: Optional[str] = None
    experience_level: Optional[Literal['beginner','intermediate','advanced']] = None
    training_frequency: Optional[int] = Field(default=None,ge=1,le=14)
    microcycle_length: Optional[int] = Field(default=None,ge=2,le=14)
    focus_muscles: Optional[list[str]] = None
    weight: Optional[float] = Field(default=None, gt=0, le=500)
    height: Optional[float] = Field(default=None, gt=0, le=300)

    @root_validator(pre=False, skip_on_failure=True)
    def check_frequency_bounds(cls, values):
        freq = values.get('training_frequency')
        cycle = values.get('microcycle_length')

        # Если переданы оба параметра, проверяем их логическое соотношение
        if freq is not None and cycle is not None:
            if freq > cycle:
                raise ValueError("Частота тренировок не может превышать длину микроцикла")
            if cycle < 2 or cycle > 14:
                raise ValueError("Длина микроцикла должна быть от 2 до 14 дней")
        return values


# --- Вспомогательные схемы для структуры JSONB (volume_budget) ---

class MuscleTarget(BaseModel):
    target_sets: int
    min_floor: int
    is_focus: bool


class BudgetConstraints(BaseModel):
    systemic_cap_per_week: int
    max_sets_per_session_per_muscle: int


class BudgetMeta(BaseModel):
    focus_muscles: List[str]
    distribution_type: str
    total_weekly_sets: int


class VolumeBudget(BaseModel):
    version: str = "1.0"
    meta: BudgetMeta
    constraints: BudgetConstraints
    weekly_targets: Dict[str, MuscleTarget]

class UpdateSettingsRequest(BaseModel):
    executable_session: ExecutionSettings | None = None
    warmup: Optional[WarmupDefaultsPatch] = None
    rest_timer_policy: RestTimerPolicyPatch | None = None
    language: Optional[Literal["ru", "en"]] = None
    locations: Optional[List[str]] = None
    prehab_flags: Optional[List[str]] = None
    effort_display_mode: Optional[Literal["hidden", "text", "rir"]] = None
    progression_factor: Optional[float] = Field(default=None, gt=0)
    weight_unit: Optional[Literal["kg", "lbs"]] = None
    weight_steps: Optional[Dict[str, float]] = None
    # Конфиг калькулятора блинов (отдельно на единицу): {barWeights, selectedBar, plates}
    plate_config_kg: Optional[Dict[str, Any]] = None
    plate_config_lbs: Optional[Dict[str, Any]] = None
    # Композиция тела: вести ли замеры-обхваты (иначе % жира только вручную).
    body_measurements_enabled: Optional[bool] = None
    # Локальные напоминания (дедлайны целей, обновление замеров).
    reminders_enabled: Optional[bool] = None
    # P0-06: ручной выбор схемы прогрессии по упражнениям — settings["progression"]["overrides"].
    # Здесь просто dict: имена схем валидирует PATCH /profile/settings (нужен
    # доступ к KNOWN_SCHEMES из api/services/progression/resolve.py, а схема
    # запроса не должна знать про сервисный слой).
    progression: Optional[Dict[str, Any]] = None
    # P0-07: тумблер контура сбора готовности.
    # {"checkin_enabled": bool}. Полностью выключает и предсессионный
    # чек-ин, и вопрос о боли в итогах тренировки.
    readiness: Optional[dict] = None

    @field_validator("rest_timer_policy", mode="before")
    @classmethod
    def rest_timer_policy_cannot_be_null(cls, value):
        if value is None:
            raise ValueError("rest_timer_policy cannot be null")
        return value
