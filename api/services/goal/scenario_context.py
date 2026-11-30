"""Read the account and split context once for a comparison pair."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.schemas.goal_scenarios import ScenarioContextRead, ScenarioDraft, SplitOption
from api.schemas.plan import GenerateConfig
from api.services.fatigue.recovery import RecoveryObservation
from api.services.fatigue.service import TRACKING_MODEL_VERSION, load_tracking_events
from api.services.goal import repository, simulate
from api.services.models import (
    AdvancedGeneratorPreset, AppUserMicrocycle, AppUserProfile, DayBlueprint, Exercise, GymProfile,
    SplitBlueprint, SplitDaySlot, TrainingBlock, UserCalendarDay, UserExercisePreference, UserGoal, UserSplit,
)
from api.services.muscle_keys import to_system_key
from api.services.periodization.position import total_length
from api.services.periodization.repository import block_state
from api.services.periodization.types import BlockState
from api.services.progression.types import SchemeContext
from api.services.rest_timer_policy import rest_timer_policy
from api.services.scheduling_engine import active_calendar_clause
from api.services.structure.microcycle_profiles import MICROCYCLE_PROFILES, DEFAULT_FOR_BEGINNER, DEFAULT_FOR_EXPERIENCED
from api.services.volume_calculator import calculate_volume_budget

REST_TYPES = {"rest", "active_rest"}


@dataclass(frozen=True)
class ScenarioContext:
    read: ScenarioContextRead
    owner_id: int
    goal: UserGoal
    profile: AppUserProfile | None
    active_split: UserSplit | None
    splits: dict[UUID, SplitBlueprint]
    volume_budget: dict
    settings: dict
    preset: dict


@dataclass(frozen=True)
class ScenarioFacts:
    context: ScenarioContext
    as_of: datetime
    zone: ZoneInfo
    pool: list[Exercise]
    level: str
    allowed_equipment: set | None
    prehab: list
    favorites: set[int]
    dislikes: set[int]
    generation: GenerateConfig
    blackout: set[int]
    active_offset: int
    workout_times: dict[date, time]
    micro_profile: str
    micro_mapping: dict
    block: BlockState | None
    block_end: date | None
    recovery_history: list[RecoveryObservation]
    goal_progression: SchemeContext | None
    goal_current: float | None
    calibration: float | None


def start_date_for(now: datetime, zone: ZoneInfo) -> date:
    return now.astimezone(zone).date() + timedelta(days=1)


def split_option(split_id: UUID, name: str, days: int, training_slots: int) -> SplitOption:
    return SplitOption(id=split_id, name=name, cycle_days=days, training_slots=training_slots,
                       sessions_per_week=round(training_slots * 7 / days, 2))


def day_muscles(day: DayBlueprint) -> tuple[str, ...]:
    if day.template_type in REST_TYPES:
        return ()
    return tuple(dict.fromkeys(
        key for target in day.muscle_targets if (key := to_system_key(target.muscle_group_id))
    ))


def initial_draft(split_id: UUID | None, budget: dict, config: dict) -> ScenarioDraft:
    focus = config.get("accent_muscles")
    if focus is None:
        accent = config.get("accent_muscle")
        focus = [accent] if accent else (budget.get("meta") or {}).get("focus_muscles") or []
    duration = config.get("duration_minutes")
    return ScenarioDraft(
        split_id=split_id,
        duration_minutes=duration if type(duration) is int and 30 <= duration <= 120 else None,
        weekly_set_budget=sum(item.get("target_sets", 0) for item in budget["weekly_targets"].values()),
        focus_muscles=list(dict.fromkeys(key for name in focus if (key := to_system_key(name))))[:2],
    )


async def load_scenario_context(
    db: AsyncSession, owner_id: int, goal: UserGoal, now: datetime,
) -> ScenarioContext:
    profile = await db.scalar(select(AppUserProfile).where(AppUserProfile.app_user_id == owner_id))
    active = await db.scalar(select(UserSplit).where(
        UserSplit.app_user_id == owner_id, UserSplit.is_active.is_(True),
    ))
    presets = await db.scalar(select(AdvancedGeneratorPreset).where(
        AdvancedGeneratorPreset.app_user_id == owner_id, AdvancedGeneratorPreset.is_default.is_(True),
    ).order_by(AdvancedGeneratorPreset.id.desc()).limit(1))
    config = (presets.settings or {}) if presets else {}
    settings = (profile.settings or {}) if profile else {}
    timezone = (profile.timezone if profile else None) or "UTC"
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    budget = (profile.volume_budget if profile else None) or calculate_volume_budget(
        (profile.experience_level if profile else None) or "beginner", [], 7,
    ).model_dump(mode="json")
    rows = (await db.scalars(select(SplitBlueprint).where(
        or_(SplitBlueprint.is_system.is_(True), SplitBlueprint.author_id == owner_id),
    ).options(selectinload(SplitBlueprint.slots).selectinload(SplitDaySlot.day)
              .selectinload(DayBlueprint.muscle_targets))
        .order_by(SplitBlueprint.name, SplitBlueprint.id))).all()
    options = []
    splits = {}
    for row in rows:
        training = sum(bool(day_muscles(slot.day)) for slot in row.slots)
        if row.length_days > 0 and row.slots and training:
            options.append(split_option(row.id, row.name, row.length_days, training))
            splits[row.id] = row
    active_id = active.blueprint_id if active and active.blueprint_id in splits else None
    exercise_name = await db.scalar(select(Exercise.name).where(
        Exercise.id == goal.exercise_id,
        or_(Exercise.source == "default", Exercise.app_user_id == owner_id),
    )) if goal.exercise_id else None
    read = ScenarioContextRead(
        goal_id=goal.id, exercise_id=goal.exercise_id, exercise_name=exercise_name,
        target_value=goal.target_value, target_reps=goal.target_reps, unit=goal.unit,
        start_date=start_date_for(now, zone), timezone=zone.key,
        draft=initial_draft(active_id, budget, config),
        sources={
            "split_id": "plan" if active_id else "default",
            "duration_minutes": "profile" if config.get("duration_minutes") is not None else "default",
            "weekly_set_budget": "profile" if profile and profile.volume_budget else "default",
            "focus_muscles": "profile" if profile or config else "default",
            "target_rir": "default",
        },
        splits=options, muscles=sorted(budget["weekly_targets"]),
    )
    return ScenarioContext(read, owner_id, goal, profile, active, splits, budget, settings, config)


def calendar_time(snapshot: dict | None, day: date, zone: ZoneInfo) -> time | None:
    value = (snapshot or {}).get("scheduled_at")
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    if instant.tzinfo is None:
        return None
    local = instant.astimezone(zone)
    return local.time() if local.date() == day else None


def stored_gym_id(value: object) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


async def load_scenario_facts(db: AsyncSession, owner_id: int, goal: UserGoal, now: datetime) -> ScenarioFacts:
    # Share the generator's equipment eligibility and rest settings with the preview.
    from api.routers.plans import _allowed_equipment, _tracking_generation_pool

    context = await load_scenario_context(db, owner_id, goal, now)
    zone = ZoneInfo(context.read.timezone)
    settings = context.settings
    level = (context.profile.experience_level if context.profile else None) or "beginner"
    pool = list((await db.scalars(select(Exercise).where(
        or_(Exercise.source == "default", Exercise.app_user_id == owner_id),
    ).order_by(Exercise.id))).all())
    raw_gym_id = stored_gym_id(settings.get("active_gym_profile_id"))
    gym_id = await db.scalar(select(GymProfile.id).where(
        GymProfile.id == raw_gym_id, GymProfile.app_user_id == owner_id,
        GymProfile.deleted_at.is_(None),
    )) if raw_gym_id else None
    # Presets can reference equipment overrides from a different named gym.
    # Use the current gym's saved availability and normalize only portable settings.
    generation = GenerateConfig(
        duration_minutes=context.read.draft.duration_minutes,
        use_supersets=bool(context.preset.get("use_supersets", False)),
        rest_timer_policy=rest_timer_policy(settings),
    )
    if context.preset.get("allowed_tracking_metrics"):
        generation = generation.model_copy(update={"allowed_tracking_metrics": [
            value for value in ("reps", "seconds", "steps") if value in context.preset["allowed_tracking_metrics"]
        ] or ["reps"]})
    pool, _ = await _tracking_generation_pool(db, owner_id, pool, gym_id, generation, settings)
    preferences = (await db.execute(select(
        UserExercisePreference.exercise_id, UserExercisePreference.preference,
    ).where(UserExercisePreference.app_user_id == owner_id))).all()
    micro = await db.scalar(select(AppUserMicrocycle).where(
        AppUserMicrocycle.app_user_id == owner_id, AppUserMicrocycle.is_active.is_(True),
    ).order_by(AppUserMicrocycle.id.desc()).limit(1))
    default_code = DEFAULT_FOR_BEGINNER if level == "beginner" else DEFAULT_FOR_EXPERIENCED
    profile_code = next((p.code for p in MICROCYCLE_PROFILES if micro and p.name == micro.name), default_code)
    block = await db.scalar(select(TrainingBlock).where(
        TrainingBlock.app_user_id == owner_id, TrainingBlock.status == "active",
    ).order_by(TrainingBlock.id.desc()).limit(1))
    state = block_state(block) if block and block.phases else None
    start = context.read.start_date
    calendar = (await db.scalars(select(UserCalendarDay).where(
        UserCalendarDay.app_user_id == owner_id, active_calendar_clause(),
        UserCalendarDay.target_date.between(start, start + timedelta(days=13)),
        UserCalendarDay.status == "planned",
    ).order_by(UserCalendarDay.target_date, UserCalendarDay.id))).all()
    selected = (context.active_split.selected_plans or {}) if context.active_split else {}
    active_day = next((row for row in calendar if row.target_date == start and row.microcycle_day_number), None)
    offset = active_day.microcycle_day_number - 1 if active_day else 0
    history = await load_tracking_events(db, owner_id, now=now,
                                         model_version=TRACKING_MODEL_VERSION, recovery_only=True)
    current = None
    progression = None
    factor = None
    if goal.exercise_id:
        current = await repository.current_e1rm(db, owner_id, goal.exercise_id)
        if current:
            progression = await repository.scheme_context(
                db, owner_id, goal.exercise_id, context.profile, known_working_e1rm=current,
            )
            sessions, success = await repository.lift_stats(db, owner_id, goal.exercise_id)
            factor = simulate.calibration_factor(await repository.adherence_ratios(db, owner_id), sessions, success)
    return ScenarioFacts(
        context=context, as_of=now, zone=zone, pool=pool, level=level,
        allowed_equipment=None if gym_id else _allowed_equipment(settings.get("locations")),
        prehab=settings.get("prehab_flags") or [],
        favorites={key for key, value in preferences if key is not None and value == "favorite"},
        dislikes={key for key, value in preferences if key is not None and value == "disliked"},
        generation=generation, blackout=set(selected.get("blackout_weekdays") or []),
        active_offset=offset, workout_times={
            row.target_date: value for row in calendar
            if not row.is_rest_day and not row.is_blackout
            and (value := calendar_time(row.obligation_snapshot, row.target_date, zone)) is not None
        },
        micro_profile=profile_code, micro_mapping=micro.days_mapping or {} if micro else {},
        block=state, block_end=date.fromordinal(min(date.max.toordinal(),
            state.start_date.toordinal() + total_length(state) - 1)) if state else None,
        recovery_history=history.recovery_history, goal_progression=progression,
        goal_current=current, calibration=factor,
    )
