"""Единственное место усталостной модели, знающее про БД.

Ядро (core.py) остаётся чистым: здесь мы только достаём подходы, превращаем
их в импульсы и складываем результат в отчёт.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.autoprogression import effort_to_rir
from api.services.fatigue import core
from api.services.fatigue.params import DEFAULT_PARAMS, MODEL_VERSION, TRACKING_MODEL_VERSION, FatigueParams
from api.services.models import (
    Exercise,
    WorkoutSession,
    WorkoutSessionExercise,
    WorkoutSessionSet,
)
from api.services.muscle_keys import to_system_key

if TYPE_CHECKING:
    from api.services.fatigue.tracking import TrackingFatigueImpulse

CONFIDENCE_COLD_START = "cold_start"
CONFIDENCE_LOW = "low"
CONFIDENCE_NORMAL = "normal"

# Ниже этой доли размеченных усилием подходов сигнал считаем слабым: без
# effort_level EF вырождается в константу и нагрузка схлопывается в тоннаж.
LOW_CONFIDENCE_LABELED_PCT = 40.0


@dataclass(frozen=True)
class ReadinessReport:
    model_version: str
    computed_at: datetime
    confidence: str
    systemic: core.Readiness
    muscular: dict[str, core.Readiness]
    mechanical: core.Readiness
    progression: core.Progression
    effort_labeled_pct: float
    imported_pct: float


@dataclass
class _Loaded:
    impulses: list[core.SetImpulse] = field(default_factory=list)
    labeled: int = 0
    total: int = 0
    imported_sessions: int = 0
    total_sessions: int = 0


async def _load(
    db: AsyncSession, app_user_id: int, now: datetime, p: FatigueParams
) -> _Loaded:
    since = now - timedelta(days=p.window_days)

    stmt = (
        select(
            WorkoutSession.id,
            WorkoutSession.started_at,
            WorkoutSession.import_source,
            WorkoutSessionSet.weight,
            WorkoutSessionSet.reps,
            WorkoutSessionSet.effort_level,
            Exercise.main_muscle_group,
            Exercise.secondary_muscle_groups,
            Exercise.fatigue_tier,
        )
        .select_from(WorkoutSessionSet)
        .join(
            WorkoutSessionExercise,
            WorkoutSessionSet.workout_session_exercise_id == WorkoutSessionExercise.id,
        )
        .join(
            WorkoutSession,
            WorkoutSessionExercise.workout_session_id == WorkoutSession.id,
        )
        .join(Exercise, WorkoutSessionExercise.exercise_id == Exercise.id)
        .where(
            WorkoutSession.app_user_id == app_user_id,
            WorkoutSession.started_at >= since,
            WorkoutSessionSet.is_completed.is_(True),
            # Разминка и дропсеты в нагрузку не идут; аномалии — тем более.
            WorkoutSessionSet.set_type == "normal",
            WorkoutSessionSet.is_anomalous.is_(False),
            WorkoutSessionSet.weight.isnot(None),
            WorkoutSessionSet.reps.isnot(None),
        )
    )

    out = _Loaded()
    seen_sessions: dict[int, bool] = {}

    for row in (await db.execute(stmt)).all():
        out.total += 1
        if row.effort_level:
            out.labeled += 1
        seen_sessions[row.id] = bool(row.import_source)

        # Exercise.main_muscle_group хранится по-русски («Грудь»), а наружу
        # отсеки обязаны называться системными ключами («chest»): по ним клиент
        # раскрашивает карту тела и подписывает группы. Без нормализации ключи
        # приходили русскими, клиентский маппинг не находил совпадений и вся
        # карта оставалась серой. to_system_key — единственный мост RU↔EN.
        # Нераспознанное имя (напр. «Предплечья», которого нет в системном
        # наборе) оставляем как есть: потерять группу хуже, чем показать её
        # исходным именем.
        main_muscle = to_system_key(row.main_muscle_group) or row.main_muscle_group
        secondary = tuple(
            to_system_key(m) or m for m in (row.secondary_muscle_groups or ()) if m
        )

        out.impulses.append(
            core.SetImpulse(
                at=row.started_at,
                weight_kg=float(row.weight),
                reps=int(row.reps),
                rir=effort_to_rir(row.effort_level),
                main_muscle=main_muscle,
                secondary_muscles=secondary,
                fatigue_tier=int(row.fatigue_tier or 2),
            )
        )

    out.total_sessions = len(seen_sessions)
    out.imported_sessions = sum(1 for v in seen_sessions.values() if v)
    return out


Event = tuple[datetime, float]


def _daily_series(
    events: list[Event], tau_hours: float, now: datetime, days: int
) -> list[float]:
    """Дневной ряд F_c за последние `days` дней, свежий день последний."""
    return [
        core.decay(events, tau_hours, now - timedelta(days=offset))
        for offset in range(days - 1, -1, -1)
    ]


def _daily_bins(events: list[Event], now: datetime, days: int) -> list[float]:
    """Суммарная нагрузка по календарным дням, свежий день последний."""
    bins = [0.0] * days
    for at, load in events:
        offset = (now.date() - at.date()).days
        if 0 <= offset < days:
            bins[days - 1 - offset] += load
    return bins


def _days_since_load(events: list[Event], now: datetime) -> float | None:
    """Сколько дней назад был последний импульс в списке событий.

    None, если отсек ни разу не грузился в окне выборки — клиенту нечего
    показать про давность, а не «0 дней назад».
    """
    if not events:
        return None
    latest = max(at for at, _ in events)
    return (now - latest).total_seconds() / 86400.0


async def compute_readiness(
    db: AsyncSession,
    app_user_id: int,
    now: datetime | None = None,
    p: FatigueParams = DEFAULT_PARAMS,
) -> ReadinessReport:
    now = now or datetime.now(timezone.utc)
    loaded = await _load(db, app_user_id, now, p)

    # Раскладываем каждый импульс по отсекам РОВНО ОДИН РАЗ и дальше работаем
    # с готовыми событиями. Иначе split_to_compartments со сборкой словарей
    # пересчитывался бы на каждый день окна и на каждую мышцу.
    systemic_events: list[Event] = []
    mechanical_events: list[Event] = []
    muscular_events: dict[str, list[Event]] = {}

    for impulse in loaded.impulses:
        loads = core.split_to_compartments(impulse, p)
        systemic_events.append((impulse.at, loads.systemic))
        mechanical_events.append((impulse.at, loads.mechanical))
        for muscle, value in loads.muscular.items():
            muscular_events.setdefault(muscle, []).append((impulse.at, value))

    window = p.window_days

    # Длина ряда для z-оценки должна отражать РЕАЛЬНУЮ длину истории, а не всегда
    # быть window_days. Иначе у новичка с парой тренировок ряд из ~33 нулей + 2
    # реальных дней даёт ложный z, а cold-start guard в readiness_z (len ряда <
    # cold_start_days) не срабатывает никогда, т.к. len всегда == window_days.
    # Считаем охват от самого раннего импульса и обрезаем по нему — короткая
    # история честно уходит в band "unknown", и ветка confidence=cold_start ниже
    # (systemic.z is None) снова становится достижимой.
    if loaded.impulses:
        earliest = min(imp.at for imp in loaded.impulses)
        history_days = (now.date() - earliest.date()).days + 1
        series_days = max(1, min(window, history_days))
    else:
        series_days = window

    systemic = core.readiness_z(
        _daily_series(systemic_events, p.tau_systemic_h, now, series_days),
        p,
        tau_hours=p.tau_systemic_h,
    )
    systemic = replace(systemic, days_since_load=_days_since_load(systemic_events, now))

    mechanical = core.readiness_z(
        _daily_series(mechanical_events, p.tau_mechanical_h, now, series_days),
        p,
        tau_hours=p.tau_mechanical_h,
    )
    mechanical = replace(mechanical, days_since_load=_days_since_load(mechanical_events, now))

    muscular = {
        muscle: replace(
            core.readiness_z(
                _daily_series(events, p.tau_muscular_h, now, series_days),
                p,
                tau_hours=p.tau_muscular_h,
            ),
            days_since_load=_days_since_load(events, now),
        )
        for muscle, events in sorted(muscular_events.items())
    }

    # Прогрессию считаем по механике: самый чувствительный к травмам канал.
    progression = core.ewma_progression(
        _daily_bins(mechanical_events, now, window), p
    )

    labeled_pct = (loaded.labeled / loaded.total * 100.0) if loaded.total else 0.0
    imported_pct = (
        loaded.imported_sessions / loaded.total_sessions * 100.0
        if loaded.total_sessions
        else 0.0
    )

    if loaded.total_sessions == 0:
        confidence = CONFIDENCE_COLD_START
    elif labeled_pct < LOW_CONFIDENCE_LABELED_PCT:
        confidence = CONFIDENCE_LOW
    else:
        confidence = CONFIDENCE_NORMAL

    if systemic.z is None:
        confidence = CONFIDENCE_COLD_START

    return ReadinessReport(
        model_version=MODEL_VERSION,
        computed_at=now,
        confidence=confidence,
        systemic=systemic,
        muscular=muscular,
        mechanical=mechanical,
        progression=progression,
        effort_labeled_pct=round(labeled_pct, 1),
        imported_pct=round(imported_pct, 1),
    )


@dataclass(frozen=True)
class TimedTrackingImpulse:
    at: datetime
    impulse: "TrackingFatigueImpulse"
    source_revision: int


@dataclass
class LoadedTrackingImpulses:
    impulses: list[TimedTrackingImpulse] = field(default_factory=list)
    total: int = 0
    labeled: int = 0
    total_sessions: int = 0
    imported_sessions: int = 0
    model_version: str = TRACKING_MODEL_VERSION


async def load_tracking_impulses(
    db: AsyncSession, app_user_id: int, now: datetime,
    p: FatigueParams = DEFAULT_PARAMS,
) -> LoadedTrackingImpulses:
    """Explicit canonical-only scale, not consumed by legacy compute_readiness.

    Saved body mass only; never resolve today's journal or current exercise
    profile into historical load. Admission is independent of projected scalars.
    """
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    from api.schemas.analytics_context import WorkoutAnalyticsSnapshot
    from api.services.volume.measure import is_working_row, contribution
    from api.services.fatigue.tracking import tracking_impulse

    since = now - timedelta(days=p.window_days)
    stmt = (select(
        WorkoutSession.id, WorkoutSession.started_at, WorkoutSession.import_source,
        WorkoutSession.analytics_snapshot,
        WorkoutSessionSet.performance_snapshot, WorkoutSessionSet.performance_revision,
        WorkoutSessionSet.analytics_load_snapshot,
        WorkoutSessionSet.set_type, WorkoutSessionSet.parent_set_id,
        WorkoutSessionSet.is_anomalous, WorkoutSessionSet.is_completed,
        Exercise.main_muscle_group, Exercise.secondary_muscle_groups, Exercise.fatigue_tier,
    ).select_from(WorkoutSessionSet)
      .join(WorkoutSessionExercise, WorkoutSessionSet.workout_session_exercise_id == WorkoutSessionExercise.id)
      .join(WorkoutSession, WorkoutSessionExercise.workout_session_id == WorkoutSession.id)
      .join(Exercise, WorkoutSessionExercise.exercise_id == Exercise.id)
      .where(WorkoutSession.app_user_id == app_user_id,
             WorkoutSession.started_at >= since, WorkoutSession.started_at <= now,
             WorkoutSessionSet.performance_snapshot.isnot(None)))
    out = LoadedTrackingImpulses()
    sessions = {}
    for row in (await db.execute(stmt)).all():
        if not (since <= row.started_at <= now) or row.performance_snapshot is None or not is_working_row(row):
            continue
        snapshot = TrackingSetSnapshot.model_validate(row.performance_snapshot)
        saved = (WorkoutAnalyticsSnapshot.model_validate(row.analytics_snapshot)
                 if row.analytics_snapshot is not None else None)
        mass = saved.body_mass if saved else None
        # The persisted capture has already validated local workout date. Do not
        # re-resolve or substitute any measurement while reading this history.
        muscles = {key: value.effective for key, value in contribution(
            row.main_muscle_group, row.secondary_muscle_groups, 1).items()}
        impulse = tracking_impulse(snapshot, mass, int(row.fatigue_tier or 2), muscles, p,
                                   load_context=row.analytics_load_snapshot)
        out.impulses.append(TimedTrackingImpulse(row.started_at, impulse, row.performance_revision))
        out.total += 1
        out.labeled += snapshot.result.effort_source == 'user'
        sessions[row.id] = bool(row.import_source)
    out.total_sessions = len(sessions)
    out.imported_sessions = sum(sessions.values())
    return out
