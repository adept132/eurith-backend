from copy import deepcopy
from api.services.scheduling_engine import active_calendar_clause
from typing import Optional as _Optional
from dataclasses import replace
from fastapi.encoders import jsonable_encoder
import copy
from datetime import date as _date
from fastapi import APIRouter, Depends, status, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy import delete, select
from api.deps import get_db
from api.services.circuit_engine import plan_circuit_blocks
from pydantic import TypeAdapter
from api.schemas.circuit import CircuitBlock
from api.schemas.plan import WorkoutPlanCreate, PlanApplyRequest
from api.services.app_user_service import get_current_app_user
from api.services.models import Mesocycle, MesocyclePhase, WorkoutPlan, AppUserProfile, WorkoutPlanExercise, \
    WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet, PlanReplacementOperation
from api.services.validator import AntiSuicideValidator, PlanExerciseInput
from api.services.scheduling_engine import SchedulingEngine
from api.services.models import AppUser, UserSplit, SplitBlueprint, SplitDaySlot, DayBlueprint, Exercise, UserCalendarDay, UserExercisePreference, AppUserMicrocycle, AdvancedGeneratorPreset, UserGoal
from api.services.volume_service import VolumeService
from api.services.plan_generator_service import build_day, filter_tracking_pool
from api.services.plan_generation_insights import (
    compare_generated_day, explain_day, missing_requested_day_issue,
    missing_volume_targets_issue,
)
from api.services.muscle_keys import key_for_muscle
from api.services.exercise_selection_engine import SelectionConfig, SelectionPolicy, SelectedExercise
from api.services.plan_duration import DurationConfig, estimate_duration_seconds, fit_to_duration
from api.services.rest_timer_policy import rest_timer_policy
from api.services.progression import repository as progression_repo
from api.services.progression.engine import plan_exercise
from api.services.progression.resolve import override_for, plan_slot_override, apply_plan_slot_range
from api.services.milestones.service import milestone_accents
from api.services.models import GymProfile, GymExerciseSetup, ExerciseLoadPreference
from api.services.gym_selection import eligible_for_gym
from api.services.load_context import resolve_allowed_modes, resolve_load_context
from api.services.active_workout_guard import ActiveWorkoutExists, ensure_no_other_active_workout
from api.schemas.plan import (
    GeneratePlanRequest, GeneratePlanResponse, GeneratedDayOut, GeneratedExerciseOut,
    ConfirmPlanRequest, ConfirmPlanResponse, GenerationInputSummary,
    GenerationComparison, GeneratePlanPreviewRequest, GeneratePlanPreviewResponse,
    GeneratorPresetCreate, GeneratorPresetUpdate, GeneratorPresetOut,
    GenerationIssue, GenerationIssueAction, PlanAssignmentRequest, PlanDurationRequest,
)
from api.schemas.commands import (ApplyCommandsRequest, ApplyCommandsResponse, CommandOut, ClarifyOut,
                                  GeneratorRuleCreate, GeneratorRuleOut, GeneratorRuleUpdate)
import uuid
from api.services.commands.schema import Command, CommandType
from api.services.commands.parser import parse as parse_comment
from api.services.commands.executor import apply as apply_commands_exec

router = APIRouter(prefix="/plans", tags=["Plans"])

LOCATION_EQUIPMENT = {
    "gym": None,
    "free_weights": {"barbell", "dumbbell", "kettlebell", "bench", "pullup_bar", "dip_bars", "bodyweight"},
    "home": {"dumbbell", "kettlebell", "band", "bodyweight", "pullup_bar"},
}


def _bind_generated_plans_to_split(user_split: UserSplit, plans: list[WorkoutPlan]) -> int:
    """Keep the legacy Workout context in sync with calendar plan binding.

    Workout Center still resolves its selected plan through
    ``UserSplit.selected_plans`` while the schedule resolves it through
    ``UserCalendarDay.plan_id``. Confirmation must update both projections or
    Workout shows "no plan" immediately after a successful generation.
    """
    if not user_split.blueprint:
        return 0

    selected = dict(user_split.selected_plans or {})
    updated = 0
    for slot in user_split.blueprint.slots:
        plan_id = SchedulingEngine._score_and_find_best_plan(
            plans=plans,
            target_day_name=slot.day.name,
            meso_tag="adaptive",
            micro_tag="adaptive",
        )
        key = str(slot.day_order)
        if plan_id is not None and selected.get(key) != plan_id:
            selected[key] = plan_id
            updated += 1
        # Частичная генерация не имеет права стирать планы остальных дней.

    if updated:
        user_split.selected_plans = selected
    return updated


def _allowed_equipment(locations) -> _Optional[set]:
    locs = locations or ["gym"]
    if any(l == "gym" for l in locs):
        return None
    allowed: set = set()
    for l in locs:
        s = LOCATION_EQUIPMENT.get(l)
        if s is None:
            return None
        allowed |= s
    return allowed or None


async def _tracking_generation_pool(db, owner_id, pool, gym_id, config, settings, manual_ids=()):
    from types import SimpleNamespace
    from api.services.bands import list_band_sets, resolve_available_bands
    from api.services.models import BandAvailabilityDefault
    bands, setups = (), []
    gym = None
    if callable(getattr(db, 'execute', None)):
        sets = await list_band_sets(db, owner_id)
        defaults = (await db.scalars(select(BandAvailabilityDefault).where(
            BandAvailabilityDefault.app_user_id == owner_id,
            BandAvailabilityDefault.gym_id == gym_id))).all() if gym_id else []
        from api.services.bands import validate_overrides
        await validate_overrides(db, owner_id, config.band_availability_overrides)
        bands = resolve_available_bands(sets, gym_id, {r.set_id:r.default_bring for r in defaults}, config.band_availability_overrides)
        if gym_id:
            from api.services.bands import owned_gym
            gym = await owned_gym(db, owner_id, gym_id)
            setups = list((await db.scalars(select(GymExerciseSetup).where(
                GymExerciseSetup.gym_id == gym_id, GymExerciseSetup.deleted_at.is_(None),
                GymExerciseSetup.is_available.is_(True)))).all())
    if gym is None:
        # Old generic gym grants ordinary categories only, one item per category.
        from api.services.equipment import CANONICAL
        allowed = _allowed_equipment((settings or {}).get('locations'))
        gym = SimpleNamespace(id=None, equipment=list(allowed if allowed is not None else CANONICAL - {'sled','sled_harness','assisted_machine'}), equipment_counts={}, implements=[])
    allowed = set(config.allowed_tracking_metrics)
    eligible = filter_tracking_pool(pool, ('reps','seconds','steps'), {'gym':gym,'setups':setups}, bands)
    return [ex for ex in eligible if ex.id in manual_ids or (getattr(ex,'tracking_profile',None) or {}).get('metric','reps') in allowed], bands


async def _named_gym_context(db, user_id, gym_id, pool, available_bands=()):
    if gym_id is None:
        return None, {}, {}
    gym = (await db.execute(select(GymProfile).where(
        GymProfile.id == gym_id, GymProfile.app_user_id == user_id,
        GymProfile.deleted_at.is_(None),
    ))).scalar_one_or_none()
    if gym is None:
        raise HTTPException(404, "Зал не найден")
    ids = [ex.id for ex in pool]
    setups = list((await db.execute(select(GymExerciseSetup).where(
        GymExerciseSetup.gym_id == gym.id,
        GymExerciseSetup.exercise_id.in_(ids),
        GymExerciseSetup.deleted_at.is_(None), GymExerciseSetup.is_available.is_(True),
    ))).scalars().all())
    preferences = {(p.exercise_source, p.exercise_id): p for p in (await db.execute(
        select(ExerciseLoadPreference).where(
            ExerciseLoadPreference.app_user_id == user_id,
            ExerciseLoadPreference.exercise_id.in_(ids),
        )
    )).scalars().all()}
    decisions, contexts = {}, {}
    for ex in pool:
        source = "user" if ex.app_user_id is not None else "global"
        rows = [s for s in setups if s.exercise_source == source and s.exercise_id == ex.id]
        preference = preferences.get((source, ex.id))
        decision = eligible_for_gym(ex, gym, rows, resolve_allowed_modes(ex.equipment_needed or [], preference, rows), available_bands)
        decisions[ex.id] = decision
        if decision.eligible and decision.selected_mode:
            context = resolve_load_context(ex.equipment_needed or [], preference, gym,
                                           [s for s in rows if s.id == decision.setup_id], decision.selected_mode)
            if context is None:
                raise HTTPException(400, "Проверьте настройки нагрузки тренажёра в выбранном зале")
            contexts[ex.id] = context
    return gym, decisions, contexts


def _gym_summary(inputs, gym):
    if gym is not None:
        inputs.gym_profile_id = gym.id
        inputs.gym_name = gym.name
        inputs.allowed_equipment = sorted(gym.equipment or [])
        inputs.equipment_locations = []
        inputs.equipment_unrestricted = False
    return inputs


def _gym_day_context(day, decisions, contexts, *, validate=False):
    exercises = []
    for ex in day.exercises:
        decision = decisions.get(ex.exercise_id)
        if decision is None or not decision.eligible:
            raise HTTPException(400, "Упражнение недоступно в выбранном зале: проверьте оборудование и настройки тренажёра")
        context = contexts.get(ex.exercise_id)
        mode = context.mode if context else None
        setup_id = context.setup_id if context else None
        if validate and ((ex.load_mode is not None and ex.load_mode != mode)
                         or (ex.setup_id is not None and ex.setup_id != setup_id)):
            raise HTTPException(400, "Режим или настройка тренажёра устарели для выбранного зала")
        snapshot = jsonable_encoder(vars(context)) if context else None
        if validate and ex.load_snapshot:
            for key in ("gym_id", "setup_id", "mode"):
                if ex.load_snapshot.get(key) not in (None, (snapshot or {}).get(key)):
                    raise HTTPException(400, "Снимок нагрузки относится к другому залу, режиму или настройке")
        exercises.append(ex.model_copy(update={"load_mode": mode, "setup_id": setup_id, "load_snapshot": snapshot}))
    return day.model_copy(update={"exercises": exercises})


def _gym_issues(days, pool, decisions):
    issues = []
    for day in days:
        for muscle, coverage in day.coverage.items():
            if coverage.get("filled", 0) >= coverage.get("target", 0):
                continue
            candidates = [ex for ex in pool if ex.id in decisions and key_for_muscle(ex.main_muscle_group) == muscle]
            if candidates and not any(decisions[ex.id].eligible for ex in candidates):
                reasons = sorted({decisions[ex.id].reason_code for ex in candidates})
                issues.append(GenerationIssue(
                    code="gym_equipment_unavailable", severity="blocking", day_tag=day.day_tag, muscle=muscle,
                    title="Нет подходящего оборудования в выбранном зале",
                    reason="Добавьте оборудование или доступный вариант тренажёра и разрешите его режим нагрузки: " + ", ".join(reasons),
                    action=GenerationIssueAction(type="change_equipment", label="Настроить оборудование зала"),
                ))
    return issues


async def _day_effort_by_tag(db: AsyncSession, app_user_id: int) -> dict[str, str]:
    """Resolve the active microcycle's tactical effort for generated day tags."""
    result = await db.execute(select(AppUserMicrocycle).where(
        AppUserMicrocycle.app_user_id == app_user_id,
        AppUserMicrocycle.is_active.is_(True),
    ))
    microcycle = result.scalars().first()
    efforts: dict[str, str] = {}
    if not microcycle:
        return efforts
    effort_rank = {"deload": 0, "easy": 1, "medium": 2, "hard": 3, "prefailure": 4, "failure": 5}
    for value in (microcycle.days_mapping or {}).values():
        if not isinstance(value, dict):
            continue
        tag = str(value.get("tag") or "").strip().lower()
        effort = str(value.get("type") or "medium").strip().lower()
        if tag and effort != "rest":
            efforts[tag] = effort
            # Repeated-day labels such as "Upper #2" share the generated plan.
            base_tag = tag.split(" #", 1)[0]
            current = efforts.get(base_tag)
            if current is None or effort_rank.get(effort, 2) > effort_rank.get(current, 2):
                # A shared plan must fit its most demanding occurrence. Separate
                # repeated-day plans will use their exact tags once enabled.
                efforts[base_tag] = effort
    return efforts


def _base_day_tag(tag: str) -> str:
    value = str(tag or "").strip()
    head, marker, tail = value.rpartition(" #")
    return head if marker and tail.isdigit() else value


async def _day_occurrences(db: AsyncSession, app_user_id: int) -> dict[str, list[tuple[str, str]]]:
    """Return the actual repeated day labels and effort from the active microcycle."""
    result = await db.execute(select(AppUserMicrocycle).where(
        AppUserMicrocycle.app_user_id == app_user_id,
        AppUserMicrocycle.is_active.is_(True),
    ))
    microcycle = result.scalars().first()
    occurrences: dict[str, list[tuple[str, str]]] = {}
    if not microcycle:
        return occurrences
    for _, value in sorted(
        (microcycle.days_mapping or {}).items(),
        key=lambda item: int(item[0]) if str(item[0]).isdigit() else 10_000,
    ):
        if not isinstance(value, dict):
            continue
        tag = str(value.get("tag") or "").strip()
        effort = str(value.get("type") or "medium").strip().lower()
        if not tag or effort == "rest":
            continue
        occurrences.setdefault(_base_day_tag(tag).lower(), []).append((tag, effort))
    return occurrences


async def _load_generation_context(db, current_user, blueprint_id):
    prof_res = await db.execute(select(AppUserProfile).where(
        AppUserProfile.app_user_id == current_user.id))
    profile = prof_res.scalar_one_or_none()
    if not profile or not profile.volume_budget:
        raise HTTPException(400, "Онбординг не завершён: нет объёмного бюджета")

    # П1-03 ч.2, финальное ревью Important 2: _resolve_accents сверяет
    # акценты вехи с ЭТОЙ id — профиль здесь уже загружен, второго похода в
    # БД ради него одного заводить незачем.
    primary_goal_id = (await db.execute(
        select(UserGoal.id).where(
            UserGoal.app_user_id == current_user.id, UserGoal.is_primary.is_(True),
        )
    )).scalar_one_or_none()

    if blueprint_id is None:
        us_res = await db.execute(select(UserSplit).where(
            UserSplit.app_user_id == current_user.id, UserSplit.is_active == True))  # noqa: E712
        active = us_res.scalar_one_or_none()
        if not active:
            raise HTTPException(400, "Нет активного сплита и не передан blueprint_id")
        blueprint_id = active.blueprint_id

    bp_res = await db.execute(
        select(SplitBlueprint).where(
            SplitBlueprint.id == blueprint_id,
            (SplitBlueprint.is_system == True)  # noqa: E712
            | (SplitBlueprint.author_id == current_user.id),
        ).options(
            selectinload(SplitBlueprint.slots).selectinload(SplitDaySlot.day)
            .selectinload(DayBlueprint.muscle_targets)))
    blueprint = bp_res.scalar_one_or_none()
    if not blueprint or not blueprint.slots:
        raise HTTPException(404, "Сплит пуст или не найден")

    pool_res = await db.execute(select(Exercise).where(
        (Exercise.source == "default") | (Exercise.app_user_id == current_user.id)))
    pool = list(pool_res.scalars().all())
    return profile, blueprint, pool, primary_goal_id


def _resolve_accents(config, profile, primary_goal_id: _Optional[int] = None) -> list[str]:
    """Акценты для генерации по убыванию приоритета.

    Явный выбор человека сильнее всего: он выбирал руками и только что.
    Дальше акценты принятой вехи — они конкретны и относятся к цели, которую
    человек себе поставил (§5.3: условия подставляются при КАЖДОЙ генерации),
    и только пока эта веха ещё остаётся ведущей целью (`primary_goal_id`,
    финальное ревью Important 2 — см. докстринг milestone_accents).
    Последними — фокус-мышцы профиля, давняя общая настройка.

    Обрезка до двух — прежнее поведение, не трогаем: генератор больше двух
    акцентов не различает. Поэтому порядок мышц в курируемой таблице значим —
    первые две и доедут.
    """
    budget = profile.volume_budget or {}
    return list(dict.fromkeys(
        config.accent_muscles
        or ([config.accent_muscle] if config.accent_muscle else [])
        or milestone_accents(profile.settings, primary_goal_id)
        or list((budget.get("meta") or {}).get("focus_muscles") or [])
    ))[:2]


def _generation_input_summary(
    profile, blueprint, request, primary_goal_id: _Optional[int] = None,
) -> GenerationInputSummary:
    budget = profile.volume_budget or {}
    weekly = budget.get("weekly_targets") or {}
    weekly_targets = {
        key: int(value.get("target_sets", 0) if isinstance(value, dict) else value)
        for key, value in weekly.items()
    }
    settings = profile.settings or {}
    locations = list(settings.get("locations") or ["gym"])
    allowed = _allowed_equipment(locations)
    config = request.config
    resolved_accents = _resolve_accents(config, profile, primary_goal_id)
    return GenerationInputSummary(
        blueprint_id=blueprint.id,
        split_name=blueprint.name,
        mode="single_day" if request.day_name else "full",
        requested_day_name=request.day_name,
        experience_level=profile.experience_level,
        training_frequency=getattr(profile, "training_frequency", 3),
        microcycle_length=getattr(profile, "microcycle_length", blueprint.length_days),
        weekly_targets=weekly_targets,
        focus_muscles=list((budget.get("meta") or {}).get("focus_muscles") or []),
        volume_distribution=(budget.get("meta") or {}).get("distribution_type"),
        equipment_locations=locations,
        equipment_unrestricted=allowed is None,
        allowed_equipment=sorted(allowed or []),
        prehab_flags=list(settings.get("prehab_flags") or []),
        allowed_tracking_metrics=config.allowed_tracking_metrics,
        duration_minutes=config.duration_minutes,
        accent_muscle=config.accent_muscle,
        accent_muscles=resolved_accents,
        repeated_days_mode=config.repeated_days_mode,
        use_supersets=config.use_supersets,
        max_superset_size=config.max_superset_size,
        timer_mode=config.timer_mode,
        fixed_rest_seconds=config.fixed_rest_seconds,
        day_effort=config.day_effort,
        rest_timer_policy=config.rest_timer_policy or rest_timer_policy(profile.settings),
    )


async def _generation_comparison(db, current_user, blueprint, days, target_date, single_day=False):
    today = _date.today()
    applied_from = max(target_date or today, today)
    generated_tags = {
        tag.lower()
        for day in days
        for tag in (day.schedule_tags or [day.day_tag])
    }

    split_result = await db.execute(
        select(UserSplit).where(
            UserSplit.app_user_id == current_user.id,
            UserSplit.is_active == True,  # noqa: E712
            UserSplit.blueprint_id == blueprint.id,
        )
    )
    user_split = split_result.scalar_one_or_none()
    split_plan_ids: set[int] = set()
    if user_split:
        slot_by_tag = {
            slot.day.name.lower(): str(slot.day_order)
            for slot in blueprint.slots
        }
        selected = user_split.selected_plans or {}
        split_plan_ids = {
            int(selected[key])
            for tag, key in slot_by_tag.items()
            if tag in generated_tags and selected.get(key) is not None
        }

    calendar_days = list((await db.execute(
        select(UserCalendarDay).where(
            active_calendar_clause(),
            UserCalendarDay.app_user_id == current_user.id,
            UserCalendarDay.target_date >= applied_from,
            UserCalendarDay.is_rest_day == False,  # noqa: E712
            UserCalendarDay.status == "planned",
            UserCalendarDay.actual_workout_session_id.is_(None),
            UserCalendarDay.day_tag.is_not(None),
        )
    )).scalars().all())
    calendar_days.sort(key=lambda day: day.target_date)
    calendar_plan_ids = {
        int(day.plan_id) for day in calendar_days
        if (day.day_tag or "").lower() in generated_tags and day.plan_id is not None
    }
    plan_ids = split_plan_ids | calendar_plan_ids
    plans = []
    if plan_ids:
        plans = list((await db.execute(
            select(WorkoutPlan)
            .where(
                WorkoutPlan.app_user_id == current_user.id,
                WorkoutPlan.id.in_(plan_ids),
            )
            .options(
                selectinload(WorkoutPlan.exercises)
                .selectinload(WorkoutPlanExercise.exercise)
            )
        )).scalars().all())
    missing_plan_ids = plan_ids - {plan.id for plan in plans}
    if missing_plan_ids:
        split_plan_ids -= missing_plan_ids
        calendar_plan_ids -= missing_plan_ids

    plans_by_tag: dict[str, list[WorkoutPlan]] = {}
    for plan in plans:
        plans_by_tag.setdefault(plan.day_tag.lower(), []).append(plan)
    preferred_plan_by_tag = {}
    for calendar_day in calendar_days:
        tag = (calendar_day.day_tag or "").lower()
        if tag in generated_tags and calendar_day.plan_id is not None:
            preferred_plan_by_tag.setdefault(tag, int(calendar_day.plan_id))
    for tag, grouped in plans_by_tag.items():
        preferred_id = preferred_plan_by_tag.get(tag)
        grouped.sort(key=lambda plan: (plan.id != preferred_id, plan.id))
    sources = {}
    for plan_id in plan_ids:
        in_calendar = plan_id in calendar_plan_ids
        in_split = plan_id in split_plan_ids
        sources[plan_id] = (
            "calendar_and_split" if in_calendar and in_split
            else "calendar" if in_calendar else "split"
        )
    dates_by_tag: dict[str, list[_date]] = {}
    for calendar_day in calendar_days:
        tag = (calendar_day.day_tag or "").lower()
        if tag in generated_tags:
            dates_by_tag.setdefault(tag, []).append(calendar_day.target_date)

    comparisons = []
    for day in days:
        tags = [tag.lower() for tag in (day.schedule_tags or [day.day_tag])]
        previous_plans = []
        affected_dates = []
        for tag in tags:
            previous_plans.extend(plans_by_tag.get(tag, []))
            affected_dates.extend(dates_by_tag.get(tag, []))
        unique_plans = list({plan.id: plan for plan in previous_plans}.values())
        comparisons.append(compare_generated_day(
            day, unique_plans, sources, sorted(set(affected_dates)),
        ))
    all_blueprint_tags = list(dict.fromkeys(
        slot.day.name for slot in sorted(blueprint.slots, key=lambda slot: slot.day_order)
        if slot.day.name.lower() not in generated_tags
        and (slot.day.template_type.value if hasattr(slot.day.template_type, "value") else str(slot.day.template_type))
        not in ("active_rest", "rest")
    ))
    return GenerationComparison(
        applied_from=applied_from,
        mode="single_day" if single_day else "full",
        days=comparisons,
        untouched_day_tags=all_blueprint_tags,
    )


def _circuit_blocks(rows, definitions=None, config=None):
    from api.services.plan_duration import rest_seconds
    duration = DurationConfig(
        timer_mode=config.timer_mode, fixed_rest_seconds=config.fixed_rest_seconds,
        day_effort=config.day_effort, rest_timer_policy=config.rest_timer_policy,
    ) if config else DurationConfig()
    try:
        return plan_circuit_blocks(rows, definitions, lambda row: rest_seconds(row.fatigue_tier, duration))
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error


def _timed_circuit_ids(blocks):
    return {block.group_id for block in blocks or [] if block.mode == 'timed_amrap'}


def _circuit_json(rows, definitions=None, config=None):
    return [block.model_dump(mode="json") for block in _circuit_blocks(rows, definitions, config)] or None


@router.post("/estimate-duration")
async def estimate_manual_plan_duration(
    request: PlanDurationRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_app_user),
):
    """Read-only estimate: no active program required, no trimming of manual sets."""
    if sum(row.target_sets for row in request.exercises) > 10000:
        raise HTTPException(422, "Слишком много подходов для расчёта")
    ids = {row.exercise_id for row in request.exercises}
    pool = (await db.execute(select(Exercise).where(
        Exercise.id.in_(ids),
        (Exercise.source == "default") | (Exercise.app_user_id == current_user.id),
    ))).scalars().all() if ids else []
    pool_by_id = {row.id: row for row in pool}
    if ids - pool_by_id.keys():
        raise HTTPException(400, "Одно из упражнений больше недоступно в справочнике")
    selected = [SelectedExercise(
        exercise_id=row.exercise_id, name=pool_by_id[row.exercise_id].name,
        sets=row.target_sets, order_index=row.order_index,
        superset_group_id=str(row.superset_group_id) if row.superset_group_id else None,
        fatigue_tier=pool_by_id[row.exercise_id].fatigue_tier,
        primary_muscle=pool_by_id[row.exercise_id].main_muscle_group,
        secondary_muscle=", ".join(pool_by_id[row.exercise_id].secondary_muscle_groups or []) or None,
        tracking_prescription=row.tracking_prescription, override_reps=row.override_reps,
    ) for row in sorted(request.exercises, key=lambda item: item.order_index)]
    config = request.config
    blocks = _circuit_blocks(request.exercises, request.circuit_blocks, config)
    seconds = estimate_duration_seconds(selected, pool_by_id, DurationConfig(
        timer_mode=config.timer_mode, fixed_rest_seconds=config.fixed_rest_seconds,
        day_effort=config.day_effort, rest_timer_policy=config.rest_timer_policy,
    ), blocks)
    return {"estimated_duration_seconds": seconds, "approximate": True}


@router.post("/generate", response_model=GeneratePlanResponse)
async def generate_plan(request: GeneratePlanRequest,
                        db: AsyncSession = Depends(get_db),
                        current_user=Depends(get_current_app_user)):
    profile, blueprint, pool, primary_goal_id = await _load_generation_context(
        db, current_user, request.blueprint_id)

    request = request.model_copy(update={"config": request.config.model_copy(update={
        "rest_timer_policy": request.config.rest_timer_policy or rest_timer_policy(profile.settings),
    })})

    allowed = _allowed_equipment((profile.settings or {}).get("locations"))
    pool, available_bands = await _tracking_generation_pool(db, current_user.id, pool, request.gym_profile_id, request.config, profile.settings)
    gym, gym_decisions, load_contexts = await _named_gym_context(
        db, current_user.id, request.gym_profile_id, pool, available_bands)
    original_pool = pool
    if gym is not None:
        pool = [ex for ex in pool if gym_decisions[ex.id].eligible]
        allowed = None  # Named-gym eligibility already checked every equipment requirement.
    prehab = (profile.settings or {}).get("prehab_flags", [])
    # Endpoint tests use a minimal sentinel instead of an AsyncSession; production
    # always has execute(). Keeping the preference layer optional also makes the
    # pure generator usable by scripts that do not have a user context.
    preference_rows = []
    if callable(getattr(db, "execute", None)):
        preference_rows = (await db.execute(select(
            UserExercisePreference.exercise_id, UserExercisePreference.preference
        ).where(
            UserExercisePreference.app_user_id == current_user.id,
            UserExercisePreference.exercise_id.is_not(None),
        ))).all()
    favorite_ids = {exercise_id for exercise_id, value in preference_rows if value == "favorite"}
    disliked_ids = {exercise_id for exercise_id, value in preference_rows if value == "disliked"}
    resolved_accents = _resolve_accents(request.config, profile, primary_goal_id)
    cfg = SelectionConfig(allowed_tracking_metrics=tuple(request.config.allowed_tracking_metrics), use_supersets=request.config.use_supersets,
                          max_superset_size=request.config.max_superset_size,
                          accent_muscle=request.config.accent_muscle,
                          accent_muscles=tuple(resolved_accents),
                          duration_minutes=request.config.duration_minutes,
                          seed=request.config.seed,
                          favorite_exercise_ids=favorite_ids,
                          disliked_exercise_ids=disliked_ids)
    effort_by_tag = (
        await _day_effort_by_tag(db, current_user.id)
        if callable(getattr(db, "execute", None)) else {}
    )
    occurrences_by_tag = (
        await _day_occurrences(db, current_user.id)
        if callable(getattr(db, "execute", None)) else {}
    )

    seen: set = set()
    days_out: list[GeneratedDayOut] = []
    original_targets_by_tag: dict[str, dict[str, int]] = {}
    generation_issues = []
    requested_day_exists = False
    for slot in sorted(blueprint.slots, key=lambda s: s.day_order):
        day_bp = slot.day
        # Single-day mode: skip every day except the requested one.
        if request.day_name and day_bp.name.lower() != _base_day_tag(request.day_name).lower():
            continue
        if request.day_name:
            requested_day_exists = True
        tmpl = day_bp.template_type.value if hasattr(day_bp.template_type, "value") else str(day_bp.template_type)
        is_rest = tmpl in ("active_rest", "rest") or not day_bp.muscle_targets
        # Dedup and tag by the day's NAME, not the template value: the scheduler
        # (SchedulingEngine._score_and_find_best_plan) matches plan.day_tag against
        # the calendar day's name (day_bp.name). Multi-word names like
        # "Arms & Shoulders" would never match the template value "arms_shoulders".
        if is_rest or day_bp.name in seen:
            continue
        seen.add(day_bp.name)

        targets_raw = await VolumeService.calculate_session_targets(db, current_user.id, day_bp.name)
        targets = {k: v["target_sets"] for k, v in targets_raw.items()}
        if not targets:
            generation_issues.append(missing_volume_targets_issue(day_bp.name))
            continue
        occurrences = occurrences_by_tag.get(day_bp.name.lower()) or [
            (day_bp.name, effort_by_tag.get(day_bp.name.lower(), request.config.day_effort))
        ]
        if request.day_name:
            requested_occurrence = next(
                (item for item in occurrences if item[0].lower() == request.day_name.lower()),
                (request.day_name, effort_by_tag.get(request.day_name.lower(), request.config.day_effort)),
            )
            variants = [requested_occurrence]
        else:
            variants = occurrences if request.config.repeated_days_mode == "separate" else [
                (day_bp.name, effort_by_tag.get(day_bp.name.lower(), request.config.day_effort))
            ]
        for variant_index, (variant_tag, effort) in enumerate(variants):
            variant_cfg = replace(
                cfg,
                seed=(cfg.seed + variant_index if cfg.seed is not None else None),
            )
            gen = build_day(variant_tag, variant_tag, targets, pool, allowed, prehab,
                            profile.experience_level, variant_cfg, SelectionPolicy(),
                            timer_mode=request.config.timer_mode,
                            fixed_rest_seconds=request.config.fixed_rest_seconds,
                            day_effort=effort,
                            rest_timer_policy=request.config.rest_timer_policy)
            schedule_tags = [variant_tag] if request.day_name else (
                [tag for tag, _ in occurrences]
                if request.config.repeated_days_mode == "shared"
                else [variant_tag]
            )
            original_targets_by_tag[variant_tag.lower()] = targets
            generated_day = GeneratedDayOut(
                day_tag=gen.day_tag, day_name=gen.day_name,
                schedule_tags=schedule_tags,
                coverage=gen.coverage, warnings=gen.warnings,
                estimated_duration_seconds=gen.estimated_duration_seconds,
                duration_limit_met=gen.duration_limit_met,
                exercises=[GeneratedExerciseOut(
                    exercise_id=e.exercise_id, name=e.name, target_sets=e.sets,
                    order_index=e.order_index, superset_group_id=e.superset_group_id,
                    fatigue_tier=e.fatigue_tier, primary_muscle=e.primary_muscle,
                    secondary_muscle=e.secondary_muscle,
                    override_reps=None, override_rir=None,
                    preference="favorite" if e.exercise_id in favorite_ids else None) for e in gen.exercises])
            days_out.append(_apply_saved_generator_rules(
                generated_day, profile, blueprint.id,
                [ex for ex in pool if ex.id not in disliked_ids] if gym is not None else pool, allowed, prehab,
                request.config, resolved_accents, favorite_ids, effort,
                validate_pool=True,
            ))
    if gym is not None:
        days_out = [_gym_day_context(day, gym_decisions, load_contexts) for day in days_out]
        for day in days_out:
            for ex in day.exercises:
                ex.preference = "favorite" if ex.exercise_id in favorite_ids else None
    days_out = await _assemble_tracking_days(db, days_out, pool, gym, available_bands)
    inputs = _gym_summary(_generation_input_summary(profile, blueprint, request, primary_goal_id), gym)
    comparison = await _generation_comparison(
        db, current_user, blueprint, days_out, request.target_date,
        single_day=request.day_name is not None,
    )
    issues = list(generation_issues)
    if gym is not None:
        issues.extend(_gym_issues(days_out, original_pool, gym_decisions))
    if request.day_name and not requested_day_exists:
        issues.append(missing_requested_day_issue(request.day_name))
    for day in days_out:
        issues.extend(explain_day(
            day,
            original_targets_by_tag.get(day.day_tag.lower(), {}),
            pool,
            allowed,
            prehab,
            request.config.duration_minutes,
            resolved_accents,
            disliked_ids,
        ))
    for day in days_out:
        day.circuit_blocks = _circuit_blocks(day.exercises, day.circuit_blocks, request.config)
    return GeneratePlanResponse(
        days=days_out,
        inputs=inputs,
        comparison=comparison,
        issues=issues,
    )


@router.post("/generate/preview", response_model=GeneratePlanPreviewResponse)
async def preview_generated_plan(
    request: GeneratePlanPreviewRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_app_user),
):
    """Refresh explanations after chat/manual draft edits without saving."""
    profile, blueprint, pool, primary_goal_id = await _load_generation_context(
        db, current_user, request.blueprint_id,
    )
    original_pool = pool
    allowed = _allowed_equipment((profile.settings or {}).get("locations"))
    pool, available_bands = await _tracking_generation_pool(db, current_user.id, pool, request.gym_profile_id, request.config, profile.settings, {row.exercise_id for day in request.days for row in day.exercises if row.selection_origin == "manual"})
    gym, gym_decisions, load_contexts = await _named_gym_context(
        db, current_user.id, request.gym_profile_id, pool, available_bands)
    if gym is not None:
        preferences = (await db.execute(select(
            UserExercisePreference.exercise_id, UserExercisePreference.preference
        ).where(UserExercisePreference.app_user_id == current_user.id))).all()
        preference_by_id = dict(preferences)
        if any(preference_by_id.get(ex.exercise_id) == "disliked" for day in request.days for ex in day.exercises):
            raise HTTPException(400, "Упражнение исключено в ваших предпочтениях")
        request = request.model_copy(update={"days": [
            _gym_day_context(day, gym_decisions, load_contexts, validate=True) for day in request.days
        ]})
        for day in request.days:
            for ex in day.exercises:
                ex.preference = preference_by_id.get(ex.exercise_id)
        pool = [ex for ex in pool if gym_decisions[ex.id].eligible]
        allowed = None
    elif any(ex.setup_id is not None or ex.load_mode is not None or ex.load_snapshot is not None
             for day in request.days for ex in day.exercises):
        raise HTTPException(400, "Для проверки настройки тренажёра выберите зал")
    prehab = (profile.settings or {}).get("prehab_flags", [])
    inputs = _gym_summary(_generation_input_summary(profile, blueprint, request, primary_goal_id), gym)
    comparison = await _generation_comparison(
        db, current_user, blueprint, request.days, request.target_date,
        single_day=request.day_name is not None,
    )
    issues = []
    day_blueprints = {slot.day.name.lower(): slot.day for slot in blueprint.slots}
    pool_by_id = {exercise.id: exercise for exercise in pool}
    refreshed_days = []
    effort_by_tag = await _day_effort_by_tag(db, current_user.id)
    for day in request.days:
        selected = [SelectedExercise(
            exercise_id=exercise.exercise_id,
            name=exercise.name,
            sets=exercise.target_sets,
            order_index=exercise.order_index,
            superset_group_id=exercise.superset_group_id,
            fatigue_tier=exercise.fatigue_tier,
            primary_muscle=exercise.primary_muscle,
            secondary_muscle=exercise.secondary_muscle,
            tracking_prescription=exercise.tracking_prescription,
            override_reps=exercise.override_reps,
        ) for exercise in day.exercises]
        if any(exercise.exercise_id not in pool_by_id for exercise in selected):
            raise HTTPException(400, "Одно из упражнений больше недоступно в справочнике")
        group_sizes: dict[str, int] = {}
        for exercise in day.exercises:
            if exercise.superset_group_id:
                key = str(exercise.superset_group_id)
                group_sizes[key] = group_sizes.get(key, 0) + 1
        blocks = _circuit_blocks(day.exercises, day.circuit_blocks, request.config)
        explicit = {block.group_id for block in day.circuit_blocks or []}
        if any(size > request.config.max_superset_size for group, size in group_sizes.items() if group not in explicit):
            raise HTTPException(
                400,
                f"В одном суперсете может быть не больше {request.config.max_superset_size} упражнений",
            )
        AntiSuicideValidator.validate_workout_plan(
            profile.experience_level if profile else "beginner",
            [PlanExerciseInput(
                exercise_id=exercise.exercise_id,
                fatigue_tier=exercise.fatigue_tier,
                primary_muscle=exercise.primary_muscle,
                secondary_muscle=exercise.secondary_muscle,
                target_sets=exercise.target_sets,
                superset_group_id=exercise.superset_group_id,
            ) for exercise in day.exercises],
            timed_groups=_timed_circuit_ids(blocks),
        )
        effort = effort_by_tag.get(_base_day_tag(day.day_tag).lower(), request.config.day_effort)
        estimated_seconds = estimate_duration_seconds(
            selected,
            pool_by_id,
            DurationConfig(
                timer_mode=request.config.timer_mode,
                fixed_rest_seconds=request.config.fixed_rest_seconds,
                day_effort=effort,
                rest_timer_policy=request.config.rest_timer_policy or rest_timer_policy(profile.settings),
            ),
            blocks,
        )
        refreshed_day = day.model_copy(update={
            "circuit_blocks": blocks,
            "estimated_duration_seconds": estimated_seconds,
            "duration_limit_met": request.config.duration_minutes is None
                or estimated_seconds <= request.config.duration_minutes * 60,
        })
        refreshed_days.append(refreshed_day)
        day_bp = day_blueprints.get(_base_day_tag(day.day_tag).lower())
        targets = {}
        if day_bp:
            raw = await VolumeService.calculate_session_targets(
                db, current_user.id, day_bp.name,
            )
            targets = {key: value["target_sets"] for key, value in raw.items()}
        issues.extend(explain_day(
            refreshed_day, targets, pool, allowed, prehab,
            request.config.duration_minutes,
            request.config.accent_muscles or (
                [request.config.accent_muscle] if request.config.accent_muscle else []
            ),
        ))
    if gym is not None:
        gym_issues = _gym_issues(refreshed_days, original_pool, gym_decisions)
        equipment_gaps = {(issue.day_tag, issue.muscle) for issue in gym_issues}
        issues = [issue for issue in issues if not (
            issue.code == "muscle_target_partially_covered"
            and (issue.day_tag, issue.muscle) in equipment_gaps
        )]
        issues.extend(gym_issues)
    refreshed_days = await _assemble_tracking_days(db, refreshed_days, pool, gym, available_bands)
    return GeneratePlanPreviewResponse(
        days=refreshed_days,
        inputs=inputs,
        comparison=comparison,
        issues=issues,
    )


@router.get("/generate/presets", response_model=list[GeneratorPresetOut])
async def list_generator_presets(
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_app_user),
):
    result = await db.execute(select(AdvancedGeneratorPreset).where(
        AdvancedGeneratorPreset.app_user_id == current_user.id,
    ).order_by(AdvancedGeneratorPreset.is_default.desc(), AdvancedGeneratorPreset.created_at.desc()))
    return list(result.scalars().all())


@router.post("/generate/presets", response_model=GeneratorPresetOut, status_code=status.HTTP_201_CREATED)
async def create_generator_preset(
    payload: GeneratorPresetCreate,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_app_user),
):
    name = payload.name.strip()
    existing = (await db.execute(select(AdvancedGeneratorPreset).where(
        AdvancedGeneratorPreset.app_user_id == current_user.id,
        AdvancedGeneratorPreset.name == name,
    ))).scalar_one_or_none()
    if existing:
        raise HTTPException(409, "Пресет с таким названием уже существует")
    if payload.is_default:
        for preset in (await db.execute(select(AdvancedGeneratorPreset).where(
            AdvancedGeneratorPreset.app_user_id == current_user.id,
            AdvancedGeneratorPreset.is_default.is_(True),
        ))).scalars().all():
            preset.is_default = False
    preset = AdvancedGeneratorPreset(
        app_user_id=current_user.id, name=name,
        settings=payload.settings, is_default=payload.is_default,
    )
    db.add(preset)
    await db.commit()
    await db.refresh(preset)
    return preset


@router.patch("/generate/presets/{preset_id}", response_model=GeneratorPresetOut)
async def update_generator_preset(
    preset_id: int,
    payload: GeneratorPresetUpdate,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_app_user),
):
    preset = (await db.execute(select(AdvancedGeneratorPreset).where(
        AdvancedGeneratorPreset.id == preset_id,
        AdvancedGeneratorPreset.app_user_id == current_user.id,
    ))).scalar_one_or_none()
    if not preset:
        raise HTTPException(404, "Пресет не найден")
    if payload.name is not None:
        name = payload.name.strip()
        duplicate = (await db.execute(select(AdvancedGeneratorPreset).where(
            AdvancedGeneratorPreset.app_user_id == current_user.id,
            AdvancedGeneratorPreset.name == name,
            AdvancedGeneratorPreset.id != preset_id,
        ))).scalar_one_or_none()
        if duplicate:
            raise HTTPException(409, "Пресет с таким названием уже существует")
        preset.name = name
    if payload.settings is not None:
        preset.settings = payload.settings
    if payload.is_default is not None:
        if payload.is_default:
            for other in (await db.execute(select(AdvancedGeneratorPreset).where(
                AdvancedGeneratorPreset.app_user_id == current_user.id,
                AdvancedGeneratorPreset.is_default.is_(True),
                AdvancedGeneratorPreset.id != preset_id,
            ))).scalars().all():
                other.is_default = False
        preset.is_default = payload.is_default
    await db.commit()
    await db.refresh(preset)
    return preset


@router.delete("/generate/presets/{preset_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_generator_preset(
    preset_id: int,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_app_user),
):
    preset = (await db.execute(select(AdvancedGeneratorPreset).where(
        AdvancedGeneratorPreset.id == preset_id,
        AdvancedGeneratorPreset.app_user_id == current_user.id,
    ))).scalar_one_or_none()
    if not preset:
        raise HTTPException(404, "Пресет не найден")
    await db.delete(preset)
    await db.commit()

@router.get("/")
async def get_plans(
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_app_user),
):
    """Получить список всех сохраненных планов пользователя."""
    return list(
        (
            await db.execute(
                select(WorkoutPlan)
                .where(
                    WorkoutPlan.app_user_id == current_user.id,
                    WorkoutPlan.is_archived.is_(False),
                    WorkoutPlan.future_replacement_plan_id.is_(None),
                )
                .order_by(WorkoutPlan.id)
            )
        ).scalars().all()
    )


@router.get("/{plan_id}")
async def get_plan(plan_id: int, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_app_user)):
    """Получить полную структуру плана вместе с упражнениями и их названиями."""
    stmt = (
        select(WorkoutPlan)
        .where(
            WorkoutPlan.id == plan_id,
            WorkoutPlan.app_user_id == current_user.id,
            WorkoutPlan.is_archived.is_(False),
        )
        .options(
            # Магия: загружаем не только связь с таблицей workout_plan_exercises,
            # но и проваливаемся глубже — в саму таблицу exercises
            selectinload(WorkoutPlan.exercises).selectinload(WorkoutPlanExercise.exercise)
        )
    )
    result = await db.execute(stmt)
    plan = result.scalar_one_or_none()

    if not plan:
        raise HTTPException(status_code=404, detail="План не найден")

    return plan

@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_workout_plan(  # <--- СДЕЛАЛИ ASYNC
        plan_data: WorkoutPlanCreate,
        db: AsyncSession = Depends(get_db),  # <--- ИЗМЕНИЛИ ТИП НА ASYNCSESSION
        current_user=Depends(get_current_app_user)
):
    """Полное сохранение плана с валидацией."""

    # 1. Новый асинхронный синтаксис вместо db.query()
    stmt = select(AppUserProfile).where(AppUserProfile.app_user_id == current_user.id)
    result = await db.execute(stmt)
    profile = result.scalar_one_or_none()

    experience_level = profile.experience_level if profile else "beginner"

    exercises_input = [
        PlanExerciseInput(
            exercise_id=ex.exercise_id, fatigue_tier=ex.fatigue_tier,
            primary_muscle=ex.primary_muscle, secondary_muscle=ex.secondary_muscle,
            target_sets=ex.target_sets, superset_group_id=ex.superset_group_id
        ) for ex in plan_data.exercises
    ]

    AntiSuicideValidator.validate_workout_plan(
        experience_level, exercises_input, timed_groups=_timed_circuit_ids(plan_data.circuit_blocks),
    )

    from api.services.replacements.plan_configuration import validate_plan_configuration
    gym_id = await validate_plan_configuration(db, current_user.id, plan_data.exercises)
    new_plan = WorkoutPlan(
        circuit_blocks=_circuit_json(plan_data.exercises, plan_data.circuit_blocks),
        gym_profile_id=gym_id,
        app_user_id=current_user.id,
        name=plan_data.name,
        day_tag=plan_data.day_tag.lower(),  # Возвращаем как было, но оставляем .lower() для надежности
        micro_tag=plan_data.micro_tag.lower(),
        meso_tag=plan_data.meso_tag.lower()
    )
    db.add(new_plan)

    await db.flush()

    for ex in plan_data.exercises:
        new_ex = WorkoutPlanExercise(
            plan_id=new_plan.id, exercise_id=ex.exercise_id,
            order_index=ex.order_index, superset_group_id=ex.superset_group_id,
            target_sets=ex.target_sets, progression_scheme=ex.progression_scheme, override_reps=ex.override_reps,
            override_rir=ex.override_rir,
            tracking_prescription=ex.tracking_prescription,
            load_mode=ex.load_mode, setup_id=ex.setup_id, load_snapshot=copy.deepcopy(ex.load_snapshot),
        )
        db.add(new_ex)

    await db.commit()
    return {"status": "success", "plan_id": new_plan.id}


async def _reject_immutable_plan_history(
    db: AsyncSession, plan: WorkoutPlan
) -> None:
    if plan.is_archived or plan.supersedes_plan_id is not None:
        raise HTTPException(
            status_code=409, detail={"error": "immutable_plan_history"}
        )
    referenced = any(
        value is not None
        for value in (
            await db.scalar(
                select(WorkoutPlan.id)
                .where(WorkoutPlan.supersedes_plan_id == plan.id)
                .limit(1)
            ),
            await db.scalar(
                select(UserCalendarDay.id)
                .where(UserCalendarDay.plan_id == plan.id)
                .limit(1)
            ),
            await db.scalar(
                select(WorkoutSession.id)
                .where(WorkoutSession.plan_id == plan.id)
                .limit(1)
            ),
            await db.scalar(
                select(PlanReplacementOperation.id)
                .where(PlanReplacementOperation.new_plan_id == plan.id)
                .limit(1)
            ),
        )
    )
    if referenced:
        raise HTTPException(
            status_code=409, detail={"error": "immutable_plan_history"}
        )


@router.put("/{plan_id}")
async def update_workout_plan(
    plan_id: int,
    plan_data: WorkoutPlanCreate,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_app_user),
):
    """Редактирование плана с сохранением подтверждённых идентификаторов слотов."""
    plan = (
        await db.execute(
            select(WorkoutPlan).where(
                WorkoutPlan.id == plan_id,
                WorkoutPlan.app_user_id == current_user.id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="План не найден")
    await _reject_immutable_plan_history(db, plan)

    # Валидация
    profile = (
        await db.execute(
            select(AppUserProfile).where(
                AppUserProfile.app_user_id == current_user.id
            )
        )
    ).scalar_one_or_none()
    experience_level = profile.experience_level if profile else "beginner"

    exercises_input = [
        PlanExerciseInput(
            exercise_id=ex.exercise_id, fatigue_tier=ex.fatigue_tier,
            primary_muscle=ex.primary_muscle, secondary_muscle=ex.secondary_muscle,
            target_sets=ex.target_sets, superset_group_id=ex.superset_group_id
        ) for ex in plan_data.exercises
    ]
    AntiSuicideValidator.validate_workout_plan(
        experience_level, exercises_input, timed_groups=_timed_circuit_ids(plan_data.circuit_blocks),
    )

    # Exact slot identity is required for absent-field preservation; never guess by exercise ID.
    existing = {row.id: row for row in (await db.scalars(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id == plan.id))).all()}
    retained_ids = set()
    for incoming in plan_data.exercises:
        if incoming.plan_exercise_id is None:
            continue
        if incoming.plan_exercise_id in retained_ids:
            raise HTTPException(409, 'Duplicate plan slot')
        retained_ids.add(incoming.plan_exercise_id)
        old = existing.get(incoming.plan_exercise_id)
        if old is None:
            raise HTTPException(404, 'Plan slot not found')
        if old.exercise_id == incoming.exercise_id:
            for field in ('load_mode','setup_id','load_snapshot','tracking_prescription','progression_scheme'):
                if field not in incoming.model_fields_set:
                    setattr(incoming, field, copy.deepcopy(getattr(old, field)))
    from api.services.replacements.plan_configuration import validate_plan_configuration
    plan.gym_profile_id = await validate_plan_configuration(db, current_user.id, plan_data.exercises, plan.gym_profile_id)
    if 'circuit_blocks' in plan_data.model_fields_set or plan.circuit_blocks is None:
        plan.circuit_blocks = _circuit_json(plan_data.exercises, plan_data.circuit_blocks)
    else:
        _circuit_blocks(plan_data.exercises, TypeAdapter(list[CircuitBlock]).validate_python(plan.circuit_blocks))
    # Обновляем метаданные
    plan.name = plan_data.name
    plan.day_tag = plan_data.day_tag
    plan.micro_tag = plan_data.micro_tag
    plan.meso_tag = plan_data.meso_tag

    # Keep owned slot identity stable so the same editor payload can be retried.
    for slot_id, old in existing.items():
        if slot_id not in retained_ids:
            await db.delete(old)
    for ex in plan_data.exercises:
        slot = existing[ex.plan_exercise_id] if ex.plan_exercise_id is not None else WorkoutPlanExercise(plan_id=plan.id)
        for field in ('exercise_id', 'order_index', 'superset_group_id', 'target_sets',
                      'progression_scheme', 'override_reps', 'override_rir',
                      'tracking_prescription', 'load_mode', 'setup_id', 'load_snapshot'):
            setattr(slot, field, copy.deepcopy(getattr(ex, field)))
        db.add(slot)

    plan.revision += 1
    await db.commit()
    return {"status": "success", "message": "План обновлен"}


@router.delete("/{plan_id}")
async def delete_plan(
    plan_id: int,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_app_user),
):
    """Удалить план."""
    plan = (
        await db.execute(
            select(WorkoutPlan).where(
                WorkoutPlan.id == plan_id,
                WorkoutPlan.app_user_id == current_user.id,
            )
        )
    ).scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="План не найден")
    await _reject_immutable_plan_history(db, plan)

    await db.delete(plan)
    await db.commit()
    return {"status": "success", "message": "План удален"}


async def _load_commands_context(db, current_user, blueprint_id):
    prof_res = await db.execute(select(AppUserProfile).where(AppUserProfile.app_user_id == current_user.id))
    profile = prof_res.scalar_one_or_none()
    pool_res = await db.execute(select(Exercise).where(
        (Exercise.source == "default") | (Exercise.app_user_id == current_user.id)))
    return profile, list(pool_res.scalars().all())


def _profile_generator_rules(profile) -> list[dict]:
    return copy.deepcopy((((profile.settings or {}) if profile else {}).get("generator_rules") or []))


def _rule_matches(rule: dict, blueprint_id, day_tag: str) -> bool:
    if not rule.get("enabled", True):
        return False
    scope = rule.get("scope")
    if scope == "all":
        return True
    if scope == "split":
        return str(rule.get("blueprint_id") or "") == str(blueprint_id or "")
    if scope == "day":
        return (
            str(rule.get("blueprint_id") or "") == str(blueprint_id or "")
            and _base_day_tag(rule.get("day_tag") or "").lower() == _base_day_tag(day_tag).lower()
        )
    return False


def _coverage_after_commands(base_coverage: dict, exercises: list[dict]) -> dict:
    filled_by_key: dict[str, int] = {}
    for exercise in exercises:
        key = key_for_muscle(exercise.get("primary_muscle"))
        if key:
            filled_by_key[key] = filled_by_key.get(key, 0) + int(exercise.get("target_sets") or 0)
    coverage = {
        key: {"target": value.get("target", 0), "filled": filled_by_key.get(key, 0)}
        for key, value in (base_coverage or {}).items()
    }
    for key, filled in filled_by_key.items():
        coverage.setdefault(key, {"target": 0, "filled": filled})
    return coverage


def _apply_saved_generator_rules(
    day: GeneratedDayOut, profile, blueprint_id, pool, allowed, prehab,
    generation_config=None, accent_muscles=(), favorite_ids=None, day_effort=None,
    validate_pool=False,
):
    matching = [
        rule for rule in _profile_generator_rules(profile)
        if _rule_matches(rule, blueprint_id, day.day_tag)
    ]
    if not matching:
        return day
    commands = [Command.from_dict(rule["command"]) for rule in matching]
    rejected_rules = []
    if validate_pool:
        eligible_ids = {ex.id for ex in pool}
        safe_commands = []
        for command in commands:
            target_id = command.params.get("to", {}).get("exercise_id") if command.type == CommandType.REPLACE_EXERCISE else None
            if target_id is not None and target_id not in eligible_ids:
                rejected_rules.append("Постоянное правило пропущено: упражнение недоступно в выбранном зале или исключено")
            else:
                safe_commands.append(command)
        commands = safe_commands
    exercises, summaries, warnings = apply_commands_exec(
        [exercise.model_dump() for exercise in day.exercises], commands, pool,
        {"allowed_equipment": allowed, "prehab_flags": prehab},
        profile.experience_level if profile else "beginner",
    )
    estimated_seconds = day.estimated_duration_seconds
    duration_limit_met = day.duration_limit_met
    if generation_config is not None:
        selected = [SelectedExercise(
            exercise_id=exercise["exercise_id"], name=exercise["name"],
            sets=exercise["target_sets"], order_index=exercise["order_index"],
            superset_group_id=exercise.get("superset_group_id"),
            fatigue_tier=exercise["fatigue_tier"], primary_muscle=exercise["primary_muscle"],
            secondary_muscle=exercise.get("secondary_muscle"),
            tracking_prescription=exercise.get("tracking_prescription"),
        ) for exercise in exercises]
        pool_by_id = {exercise.id: exercise for exercise in pool}
        if all(exercise.exercise_id in pool_by_id for exercise in selected):
            duration_result = fit_to_duration(
                selected, pool_by_id, generation_config.duration_minutes,
                DurationConfig(
                    timer_mode=generation_config.timer_mode,
                    fixed_rest_seconds=generation_config.fixed_rest_seconds,
                    day_effort=day_effort or generation_config.day_effort,
                    rest_timer_policy=generation_config.rest_timer_policy or rest_timer_policy(profile.settings),
                ),
                accent_muscles=accent_muscles,
                favorite_ids=favorite_ids or set(),
            )
            exercise_by_id = {exercise["exercise_id"]: exercise for exercise in exercises}
            exercises = [{
                **exercise_by_id[row.exercise_id],
                "target_sets": row.sets,
                "order_index": row.order_index,
                "superset_group_id": row.superset_group_id,
            } for row in duration_result.exercises]
            estimated_seconds = duration_result.estimated_seconds
            duration_limit_met = duration_result.limit_met
    applied = [f"Постоянное правило: {summary}" for summary in summaries if summary]
    return GeneratedDayOut(
        day_tag=day.day_tag,
        day_name=day.day_name,
        schedule_tags=day.schedule_tags,
        exercises=exercises,
        coverage=_coverage_after_commands(day.coverage, exercises),
        warnings=[*day.warnings, *applied, *warnings, *rejected_rules],
        estimated_duration_seconds=estimated_seconds,
        duration_limit_met=duration_limit_met,
    )


@router.get("/commands/rules", response_model=list[GeneratorRuleOut])
async def list_generator_rules(db: AsyncSession = Depends(get_db), current_user=Depends(get_current_app_user)):
    profile = (await db.execute(select(AppUserProfile).where(
        AppUserProfile.app_user_id == current_user.id,
    ))).scalar_one_or_none()
    return _profile_generator_rules(profile)


@router.post("/commands/rules", response_model=GeneratorRuleOut, status_code=status.HTTP_201_CREATED)
async def create_generator_rule(payload: GeneratorRuleCreate, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_app_user)):
    profile = (await db.execute(select(AppUserProfile).where(
        AppUserProfile.app_user_id == current_user.id,
    ))).scalar_one_or_none()
    if not profile:
        raise HTTPException(404, "Профиль не найден")
    if payload.scope in ("day", "split") and not payload.blueprint_id:
        raise HTTPException(400, "Для этой области нужен сплит")
    if payload.scope == "day" and not payload.day_tag:
        raise HTTPException(400, "Для правила дня нужен тип дня")
    rule = {
        "id": str(uuid.uuid4()), "command": payload.command.model_dump(),
        "scope": payload.scope, "blueprint_id": payload.blueprint_id,
        "day_tag": payload.day_tag, "enabled": True,
    }
    settings = dict(profile.settings or {})
    settings["generator_rules"] = [*_profile_generator_rules(profile), rule]
    profile.settings = settings
    await db.commit()
    return rule


@router.patch("/commands/rules/{rule_id}", response_model=GeneratorRuleOut)
async def update_generator_rule(rule_id: str, payload: GeneratorRuleUpdate, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_app_user)):
    profile = (await db.execute(select(AppUserProfile).where(AppUserProfile.app_user_id == current_user.id))).scalar_one_or_none()
    rules = _profile_generator_rules(profile)
    rule = next((item for item in rules if item.get("id") == rule_id), None)
    if not rule:
        raise HTTPException(404, "Правило не найдено")
    rule["enabled"] = payload.enabled
    settings = dict(profile.settings or {}); settings["generator_rules"] = rules; profile.settings = settings
    await db.commit()
    return rule


@router.delete("/commands/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_generator_rule(rule_id: str, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_app_user)):
    profile = (await db.execute(select(AppUserProfile).where(AppUserProfile.app_user_id == current_user.id))).scalar_one_or_none()
    rules = _profile_generator_rules(profile)
    filtered = [item for item in rules if item.get("id") != rule_id]
    if len(filtered) == len(rules):
        raise HTTPException(404, "Правило не найдено")
    settings = dict(profile.settings or {}); settings["generator_rules"] = filtered; profile.settings = settings
    await db.commit()


@router.post("/commands/apply", response_model=ApplyCommandsResponse)
async def apply_commands(request: ApplyCommandsRequest, db: AsyncSession = Depends(get_db),
                         current_user=Depends(get_current_app_user)):
    profile, pool = await _load_commands_context(db, current_user, request.context.get("blueprint_id"))
    exp = profile.experience_level if profile else "beginner"

    log = [Command.from_dict(c.model_dump()) for c in request.command_log]
    draft_ex = [e.model_dump() for e in request.base_draft.exercises]

    clarify = None
    parsed = []
    if request.new_comment:
        new_cmds = parse_comment(request.new_comment, draft_ex, rng_seed=len(log))
        clar = next((c for c in new_cmds if c.type == CommandType.CLARIFY), None)
        if clar:
            clarify = ClarifyOut(**clar.params)
        else:
            log = log + new_cmds
            parsed = new_cmds

    settings = (profile.settings if profile else {}) or {}
    allowed = _allowed_equipment(settings.get("locations")) if profile else None
    ctx = {"allowed_equipment": allowed, "prehab_flags": settings.get("prehab_flags", [])}
    from api.schemas.plan import GenerateConfig
    from pydantic import ValidationError
    try:
        config = GenerateConfig.model_validate(request.context.get('config') or {'allowed_tracking_metrics': request.context.get('allowed_tracking_metrics', ['reps'])})
    except ValidationError as exc:
        raise HTTPException(422, 'Invalid generator configuration') from exc
    command_candidates = pool
    pool, available_bands = await _tracking_generation_pool(db, current_user.id, pool, request.context.get('gym_profile_id'), config, settings)
    gym, decisions, contexts = await _named_gym_context(db, current_user.id, request.context.get('gym_profile_id'), pool, available_bands)
    if gym:
        pool = [ex for ex in pool if decisions[ex.id].eligible]
        ctx['allowed_equipment'] = None
    eligible_ids = {ex.id for ex in pool}
    manual_ids = {row.exercise_id for row in request.base_draft.exercises if row.selection_origin == 'manual'}
    assembly_pool = pool
    if manual_ids:
        manual_pool, _ = await _tracking_generation_pool(db, current_user.id, command_candidates, request.context.get('gym_profile_id'), config, settings, manual_ids)
        _, manual_decisions, manual_contexts = await _named_gym_context(db, current_user.id, request.context.get('gym_profile_id'), manual_pool, available_bands)
        manual_pool = [ex for ex in manual_pool if not gym or manual_decisions[ex.id].eligible]
        manual_ids &= {ex.id for ex in manual_pool}
        assembly_pool = manual_pool
        decisions.update(manual_decisions)
        contexts.update(manual_contexts)
    draft_ex = [ex for ex in draft_ex if ex['exercise_id'] in eligible_ids | manual_ids]
    log = [cmd for cmd in log if cmd.type != CommandType.REPLACE_EXERCISE or cmd.params.get('to', {}).get('exercise_id') in (None, *eligible_ids)]
    final_ex, _summaries, warns = apply_commands_exec(draft_ex, log, pool, ctx, exp)

    # Fix 3: recompute coverage["filled"] from the post-command exercise list
    # instead of echoing request.base_draft.coverage unchanged — otherwise the
    # mobile "цели X/Y" goal indicator goes stale as soon as commands add/remove
    # exercises. Semantics mirror plan_generator_service.build_day: filled =
    # sum of target_sets for exercises whose primary_muscle maps (via
    # key_for_muscle) to that EN system key. Each base-coverage key keeps its
    # original (fixed) target; keys that only appear post-edit (e.g. via
    # ADD_MUSCLE) are added with target=0 so newly-covered muscles show up too.
    coverage = _coverage_after_commands(request.base_draft.coverage, final_ex)

    # NOTE: pydantic v2's `model_copy(update=...)` does NOT validate/coerce the
    # updated fields, and BaseModel construction skips re-validating a field
    # whose value is *already* an instance of the target model class (default
    # `revalidate_instances='never'`). Both combined mean a plain
    # `request.base_draft.model_copy(update={"exercises": final_ex, ...})`
    # followed by `ApplyCommandsResponse(final_draft=final_draft, ...)` would
    # silently leave `final_draft.exercises` as raw dicts (verified: attribute
    # access like `e.exercise_id` then raises AttributeError). Rebuilding via
    # the normal GeneratedDayOut(...) constructor forces full validation, so
    # `final_ex` (plain dicts from the executor) is coerced into
    # GeneratedExerciseOut instances.
    final_draft = GeneratedDayOut(
        day_tag=request.base_draft.day_tag, day_name=request.base_draft.day_name,
        coverage=coverage, exercises=final_ex, warnings=warns)
    if gym:
        final_draft = _gym_day_context(final_draft, decisions, contexts, validate=True)
    elif any(row.setup_id or row.load_mode or row.load_snapshot for row in final_draft.exercises):
        raise HTTPException(400, "Select a gym to validate physical equipment")
    final_draft = (await _assemble_tracking_days(db, [final_draft], assembly_pool, gym, available_bands))[0]
    reply = clarify.question if clarify else ("Готово: " + "; ".join(c.summary for c in parsed) if parsed else "Ок.")
    return ApplyCommandsResponse(
        final_draft=final_draft,
        parsed_commands=[CommandOut(**c.to_dict()) for c in (log if not clarify else [])],
        reply=reply, clarify=clarify)


@router.post("/{plan_id}/assign")
async def assign_plan_to_calendar(plan_id: int, payload: PlanAssignmentRequest,
        db: AsyncSession = Depends(get_db), current_user=Depends(get_current_app_user)):
    """Assign an owned template to the current schedule; unlike /apply, no session."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    from datetime import datetime, timezone
    from api.services.plan_assignment import select_assignment_days
    from api.services.scheduling_engine import active_calendar_clause
    await db.execute(select(AppUser.id).where(AppUser.id==current_user.id).with_for_update())
    plan=(await db.execute(select(WorkoutPlan).where(WorkoutPlan.id==plan_id,
        WorkoutPlan.app_user_id==current_user.id,WorkoutPlan.is_archived.is_(False)).with_for_update())).scalar_one_or_none()
    if plan is None:raise HTTPException(404,'Plan not found')
    from api.services.plan_replacement import reject_superseded_plan
    await reject_superseded_plan(db,current_user.id,plan)
    profile=(await db.execute(select(AppUserProfile).where(AppUserProfile.app_user_id==current_user.id))).scalar_one_or_none()
    try:tz=ZoneInfo(getattr(profile,'timezone',None) or 'UTC')
    except (ZoneInfoNotFoundError,ValueError):tz=timezone.utc
    today=datetime.now(tz).date()
    if payload.target_date<today:raise HTTPException(422,'Cannot assign a plan to history')
    rows=list((await db.execute(select(UserCalendarDay).where(
        UserCalendarDay.app_user_id==current_user.id,active_calendar_clause(),
        UserCalendarDay.target_date>=today).order_by(UserCalendarDay.target_date).with_for_update())).scalars().all())
    reference=next((day for day in rows if day.target_date==payload.target_date),None)
    if reference is None:raise HTTPException(409,'Selected date is outside the current schedule')
    if reference.day_tag!=plan.day_tag:raise HTTPException(409,'Plan and calendar training day types differ')
    try:targets=select_assignment_days(rows,reference,payload,today)
    except ValueError as error:raise HTTPException(409,str(error)) from error
    if not targets:raise HTTPException(409,'No eligible days in the current schedule')
    if payload.expected_calendar_day_ids is not None and sorted(payload.expected_calendar_day_ids)!=sorted(day.id for day in targets):
        raise HTTPException(409,'Schedule changed since preview; review the assignment again')
    # A session can exist while the calendar row is still marked planned.
    target_dates={day.target_date for day in targets}
    active=(await db.execute(select(WorkoutSession).where(
        WorkoutSession.app_user_id==current_user.id,WorkoutSession.status=='active'))).scalars().first()
    if active and (getattr(active,'calendar_day_id',None) in {day.id for day in targets}
            or (getattr(active,'calendar_day_id',None) is None and active.started_at
                and active.started_at.astimezone(tz).date() in target_dates)):
        raise HTTPException(409,'A selected day already has an active workout')
    for day in targets:
        day.plan_id=plan.id
        day.volume_adjustments=None
    response={'status':'assigned','assigned_count':len(targets),
        'first_date':min(day.target_date for day in targets).isoformat(),
        'last_date':max(day.target_date for day in targets).isoformat(),
        'schedule_end':max(day.target_date for day in rows if day.block_id==reference.block_id).isoformat()}
    await db.commit()
    return response


@router.post("/{plan_id}/apply")
async def apply_plan_to_calendar(
        plan_id: int,
        payload: PlanApplyRequest,
        db: AsyncSession = Depends(get_db),
        current_user=Depends(get_current_app_user)
):
    """Применить план к календарю (создать тренировочную сессию)."""

    await db.execute(select(AppUser.id).where(AppUser.id == current_user.id).with_for_update())
    # 1. Достаем план вместе с его упражнениями
    stmt = (
        select(WorkoutPlan)
        .where(
            WorkoutPlan.id == plan_id,
            WorkoutPlan.app_user_id == current_user.id,
            WorkoutPlan.is_archived.is_(False),
        )
        .options(selectinload(WorkoutPlan.exercises))
        .with_for_update()
    )
    result = await db.execute(stmt)
    plan = result.scalar_one_or_none()

    if not plan:
        raise HTTPException(status_code=404, detail="План не найден")

    from api.services.plan_replacement import reject_superseded_plan
    await reject_superseded_plan(db, current_user.id, plan)

    try:
        await ensure_no_other_active_workout(db, current_user.id)
    except ActiveWorkoutExists as exc:
        raise HTTPException(status_code=409, detail="Active workout already exists") from exc

    # 2. Создаем новую тренировочную сессию
    new_session = WorkoutSession(
        circuit_blocks=copy.deepcopy(plan.circuit_blocks),
        app_user_id=current_user.id,
        source="plan",
        status="active",
        plan_id=plan.id,
        gym_profile_id=plan.gym_profile_id,
        gym_snapshot=copy.deepcopy(plan.gym_snapshot),
        # notes=f"Применено из плана: {plan.name} (Режим: {payload.apply_mode})"
    )
    db.add(new_session)
    await db.flush()  # Получаем ID сессии

    # P0-06 C1: этот эндпоинт — один из путей создания WorkoutSessionExercise
    # без вызова движка прогрессии (см. также api/routers/workout_center.py
    # start_workout). Без явного расчёта и сохранения предписания здесь
    # тренировка, применённая через /plans/{id}/apply, тоже никогда не
    # получила бы prescription в истории.
    profile_result = await db.execute(
        select(AppUserProfile).where(AppUserProfile.app_user_id == current_user.id)
    )
    profile = profile_result.scalars().first()
    experience_level = profile.experience_level if profile else None
    settings = profile.settings if profile else None

    # У новой сессии (см. WorkoutSession выше) нет ни app_user_mesocycle_id,
    # ни mesocycle_phase — этот эндпоинт не привязывает сессию к мезоциклу.
    # resolve_phase_effort_tier с (None, None) синхронно вернёт дефолт
    # "medium" без запроса — тот же результат, что и раньше неявно.
    phase_effort_tier = await progression_repo.resolve_phase_effort_tier(
        db, new_session.app_user_mesocycle_id, new_session.mesocycle_phase
    )

    exercise_ids = [plan_ex.exercise_id for plan_ex in plan.exercises]
    exercises_by_id: dict[int, Exercise] = {}
    if exercise_ids:
        ex_rows = await db.execute(select(Exercise).where(Exercise.id.in_(exercise_ids)))
        exercises_by_id = {e.id: e for e in ex_rows.scalars().all()}

    from api.services.progression.metric_repository import load_metric_history_batch
    metric_history = await load_metric_history_batch(db, current_user.id, [item.exercise_id for item in plan.exercises])
    # 3. Переносим упражнения из плана в сессию
    circuit_definitions = {block["group_id"]: block for block in new_session.circuit_blocks or []}
    for plan_ex in plan.exercises:
        block = circuit_definitions.get(str(plan_ex.superset_group_id))
        timed = block is not None and block["mode"] == "timed_amrap"
        session_ex = WorkoutSessionExercise(
            workout_session_id=new_session.id,
            exercise_id=plan_ex.exercise_id,
            source_plan_exercise_id=plan_ex.id,
            order_index=plan_ex.order_index,
            # Преобразуем UUID в строку, если он есть
            superset_group=str(plan_ex.superset_group_id) if plan_ex.superset_group_id else None,
            # Блокер 2 (финальное ревью P0-06): раньше target_sets плана не
            # попадал в строку сессии — build_context брал дефолт
            # (session_exercise.target_sets or 3), и предписание считалось
            # на 3 подхода, даже если план говорил, скажем, 5. Строки
            # WorkoutSessionSet ниже создаются по plan_ex.target_sets
            # правильно, разъезжались только они и предписание.
            target_sets=None if timed else plan_ex.target_sets,
            tracking_defaults=deepcopy(plan_ex.tracking_prescription),
            active_load_mode=plan_ex.load_mode,
            active_setup_id=plan_ex.setup_id,
        )
        db.add(session_ex)
        await db.flush()  # Получаем ID упражнения в сессии

        # 4. Создаем пустые подходы в соответствии с target_sets
        for set_num in range(1, (session_ex.target_sets or 0) + 1):
            new_set = WorkoutSessionSet(
                workout_session_exercise_id=session_ex.id,
                set_number=set_num,
                set_type="normal",
                is_completed=False  # Подходы изначально не выполнены
            )
            db.add(new_set)

        # Resolve saved slot range/RIR before building the future assignment.
        session_ex.exercise = exercises_by_id.get(plan_ex.exercise_id)
        apply_plan_slot_range(session_ex, plan_ex)
        if timed:
            continue
        ctx = await progression_repo.build_context(
            db,
            session_ex,
            current_user.id,
            experience_level,
            settings,
            phase_effort_tier=phase_effort_tier,
            metric_history=metric_history,
        )
        prescription = plan_exercise(
            ctx, override=plan_slot_override(settings, session_ex.exercise_id, plan_ex, ctx)
        )
        progression_repo.persist_prescription(session_ex, prescription)

    await db.commit()

    return {
        "status": "success",
        "message": "План успешно применен",
        "session_id": new_session.id
    }


@router.post("/generate/confirm", response_model=ConfirmPlanResponse)
async def confirm_generated_plan(request: ConfirmPlanRequest,
                                 db: AsyncSession = Depends(get_db),
                                 current_user=Depends(get_current_app_user)):
    prof_res = await db.execute(select(AppUserProfile).where(
        AppUserProfile.app_user_id == current_user.id))
    profile = prof_res.scalar_one_or_none()
    experience = profile.experience_level if profile else "beginner"

    if not request.days:
        raise HTTPException(400, "Нет тренировочных дней для сохранения")
    if request.mode == "single_day" and len(request.days) != 1:
        raise HTTPException(400, "Однодневный режим принимает ровно один день")

    # Resolve every day before writing any plans. Preview JSON is untrusted;
    # catalog ownership, gym inventory and enabled modes may have changed.
    days = request.days
    gym = None
    gym_snapshot = None
    exercise_ids = {e.exercise_id for day in days for e in day.exercises}
    all_candidates = list((await db.scalars(select(Exercise).where(Exercise.id.in_(exercise_ids),
        ((Exercise.app_user_id.is_(None) & (Exercise.source == 'default')) | (Exercise.app_user_id == current_user.id))))).all())
    eligible, available_bands = await _tracking_generation_pool(db, current_user.id, all_candidates, request.gym_profile_id, request.config, profile.settings if profile else {}, {row.exercise_id for day in days for row in day.exercises if row.selection_origin == "manual"})
    if {ex.id for ex in eligible} != exercise_ids:
        raise HTTPException(400, 'Exercise metric or equipment is not allowed for generation')
    if request.gym_profile_id is not None:
        exercise_ids = {e.exercise_id for day in days for e in day.exercises}
        pool = list((await db.execute(select(Exercise).where(
            Exercise.id.in_(exercise_ids),
            ((Exercise.app_user_id.is_(None) & (Exercise.source == "default"))
             | (Exercise.app_user_id == current_user.id)),
        ))).scalars().all())
        if {e.id for e in pool} != exercise_ids:
            raise HTTPException(400, "Упражнение недоступно")
        gym, decisions, contexts = await _named_gym_context(
            db, current_user.id, request.gym_profile_id, pool, available_bands)
        refreshed_days = []
        for day in days:
            refreshed = _gym_day_context(day, decisions, contexts, validate=True)
            for original, resolved in zip(day.exercises, refreshed.exercises):
                if original.load_mode != resolved.load_mode or original.setup_id != resolved.setup_id:
                    raise HTTPException(400, "Режим или настройка тренажёра устарели: обновите предпросмотр")
            refreshed_days.append(refreshed)
        days = refreshed_days
        gym_snapshot = jsonable_encoder({
            "id": gym.id, "name": gym.name, "revision": gym.revision,
            "equipment": gym.equipment, "bars": gym.bars,
            "discs": gym.discs, "steps": gym.steps,
        })
    elif any(e.load_mode is not None or e.setup_id is not None or e.load_snapshot is not None
             for day in days for e in day.exercises):
        raise HTTPException(400, "Для сохранения настроек нагрузки выберите зал")

    from api.services.replacements.plan_configuration import validate_plan_configuration
    await validate_plan_configuration(db, current_user.id, [row for day in days for row in day.exercises], gym.id if gym else None)
    days = await _assemble_tracking_days(db, days, all_candidates, gym, available_bands)
    if gym_snapshot is None:
        gym_snapshot = {}
    gym_snapshot['generator_config'] = request.config.model_dump(mode='json')
    today = _date.today()
    # Генератор меняет только текущие/будущие назначения. Переданная из
    # старой ссылки дата не должна переписывать историю пользователя.
    applied_from = max(request.target_date or today, today)
    created: list[int] = []
    created_plans: list[WorkoutPlan] = []
    for day in days:
        AntiSuicideValidator.validate_workout_plan(
            experience,
            [PlanExerciseInput(exercise_id=e.exercise_id, fatigue_tier=e.fatigue_tier,
                               primary_muscle=e.primary_muscle, secondary_muscle=e.secondary_muscle,
                               target_sets=e.target_sets,
                               superset_group_id=e.superset_group_id) for e in day.exercises],
            timed_groups=_timed_circuit_ids(day.circuit_blocks))
        plan = WorkoutPlan(app_user_id=current_user.id,
                           circuit_blocks=_circuit_json(day.exercises, day.circuit_blocks, request.config),
                           gym_profile_id=gym.id if gym else None,
                           gym_snapshot=copy.deepcopy(gym_snapshot),
                           name=f"{day.day_name} (сгенерировано)",
                           day_tag=day.day_tag.lower(), micro_tag="adaptive", meso_tag="adaptive")
        db.add(plan)
        await db.flush()
        created_plans.append(plan)
        for e in day.exercises:
            db.add(WorkoutPlanExercise(
                plan_id=plan.id, exercise_id=e.exercise_id, order_index=e.order_index,
                superset_group_id=e.superset_group_id, target_sets=e.target_sets,
                load_mode=e.load_mode, setup_id=e.setup_id,
                load_snapshot=copy.deepcopy(e.load_snapshot),
                tracking_prescription=copy.deepcopy(e.tracking_prescription),
                override_reps=e.override_reps, override_rir=e.override_rir, progression_scheme=e.progression_scheme))
        created.append(plan.id)
    us_res = await db.execute(
        select(UserSplit)
        .where(
            UserSplit.app_user_id == current_user.id,
            UserSplit.is_active == True,  # noqa: E712
        )
        .options(
            selectinload(UserSplit.blueprint)
            .selectinload(SplitBlueprint.slots)
            .selectinload(SplitDaySlot.day)
        )
    )
    user_split = us_res.scalars().first()
    if user_split:
        # selected_plans — недатированный legacy-контекст. Будущий план не
        # должен становиться «текущим» раньше выбранной даты; календарь ниже
        # уже хранит точное назначение на каждый будущий день.
        if applied_from == today:
            _bind_generated_plans_to_split(user_split, created_plans)
        # Назначаем только созданные типы дней и только начиная с выбранной
        # даты. Остальные планы и прошлые дни остаются нетронутыми.
        by_tag = {
            tag.lower(): plan.id
            for day, plan in zip(request.days, created_plans)
            for tag in (day.schedule_tags or [day.day_tag])
        }
        calendar_days = list((await db.execute(
            select(UserCalendarDay).where(
                active_calendar_clause(),
                UserCalendarDay.app_user_id == current_user.id,
                UserCalendarDay.target_date >= applied_from,
                UserCalendarDay.is_rest_day == False,  # noqa: E712
                UserCalendarDay.status == "planned",
                UserCalendarDay.actual_workout_session_id.is_(None),
            )
        )).scalars().all())
        calendar_changed = False
        for calendar_day in calendar_days:
            plan_id = by_tag.get((calendar_day.day_tag or "").lower())
            if plan_id is not None and calendar_day.plan_id != plan_id:
                calendar_day.plan_id = plan_id
                calendar_changed = True
        if calendar_changed:
            from api.services.analytics.state import mark_dirty
            await mark_dirty(db, current_user.id)
        await db.commit()
    else:
        await db.commit()

    return ConfirmPlanResponse(
        status="success",
        created_plan_ids=created,
        applied_from=applied_from,
        updated_day_tags=list(dict.fromkeys(
            tag for day in request.days for tag in (day.schedule_tags or [day.day_tag])
        )),
    )


async def _assemble_tracking_days(db, days, pool, gym, bands):
    from api.services.exercise_tracking.current_equipment import assemble_current_tracking_defaults
    by_id = {ex.id:ex for ex in pool}
    for day in days:
        for row in day.exercises:
            source = by_id.get(row.exercise_id)
            if source is not None and not getattr(source, 'tracking_profile', None):
                row.tracking_prescription = None
                row.tracking_metric = 'reps'
                row.tracking_exercise_id = source.id
            if source is not None and getattr(source, 'tracking_profile', None):
                row.tracking_metric = source.tracking_profile['metric']
                setup = await db.get(GymExerciseSetup, row.setup_id) if row.setup_id else None
                previous = row.tracking_prescription if row.tracking_exercise_id == source.id else None
                row.tracking_prescription = await assemble_current_tracking_defaults(db, source, gym, bands, previous, setup)
                row.tracking_exercise_id = source.id
    return days
