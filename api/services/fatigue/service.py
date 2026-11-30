"""Единственное место усталостной модели, знающее про БД.

Ядро (core.py) остаётся чистым: здесь мы только достаём подходы, превращаем
их в импульсы и складываем результат в отчёт.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.autoprogression import effort_to_rir
from api.services.fatigue import core
from api.services.fatigue.params import DEFAULT_PARAMS, MODEL_VERSION, TRACKING_MODEL_VERSION, FatigueParams
from api.services.fatigue.recovery import RecoveryHistory, RecoveryObservation, legacy_observation, estimate_recovery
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
    tracking: object | None = None
    can_postpone_deload: bool = True
    recovery: RecoveryHistory | None = None


@dataclass
class _Loaded:
    impulses: list[core.SetImpulse] = field(default_factory=list)
    labeled: int = 0
    total: int = 0
    imported_sessions: int = 0
    total_sessions: int = 0


async def _load(
    db: AsyncSession, app_user_id: int, now: datetime, p: FatigueParams,
    *, exclude_workout_uuid: str | None = None, exclude_workout_id: int | None = None,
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
            WorkoutSession.started_at <= now,
            WorkoutSessionSet.is_completed.is_(True),
            # Разминка и дропсеты в нагрузку не идут; аномалии — тем более.
            WorkoutSessionSet.set_type == "normal",
            WorkoutSessionSet.is_anomalous.is_(False),
            WorkoutSessionSet.weight.isnot(None),
            WorkoutSessionSet.reps.isnot(None),
        )
    )

    if exclude_workout_uuid:
        from sqlalchemy import or_
        stmt = stmt.where(or_(WorkoutSession.client_uuid.is_(None),WorkoutSession.client_uuid != exclude_workout_uuid))
    if exclude_workout_id is not None:
        stmt = stmt.where(WorkoutSession.id != exclude_workout_id)
    out = _Loaded()
    seen_sessions: dict[int, bool] = {}

    for row in (await db.execute(stmt)).all():
        if row.started_at > now:
            continue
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


async def load_replacement_fatigue_evidence(db, owner_id: int, *, now: datetime,
                                          active_workout_uuid=None, active_snapshot=None, active_workout_id=None):
    """Owner-only replay input; active snapshot replaces, never adds to, DB facts.

    This exports deployed legacy model input without capturing regional references
    or writing analytics. Canonical observations accompany the input with explicit
    incomplete coverage until the tracking model's reference input is available.
    """
    from dataclasses import asdict
    from api.services.replacements.policy import normalize_working_fact
    from api.services.exercise_tracking.legacy import legacy_scalar_eligible
    from api.services.volume.measure import is_working_row
    from types import SimpleNamespace
    loaded=await _load(db,owner_id,now,DEFAULT_PARAMS,exclude_workout_uuid=active_workout_uuid,exclude_workout_id=active_workout_id)
    historical=[asdict(i) for i in loaded.impulses]
    for item in historical: item['at']=item['at'].isoformat()
    active=[]; covered=[]; incomplete=[]
    from api.services.models import ExerciseLoadReference
    # Raw saved P1-11 inputs preserve alternative metrics. Full canonical history
    # is needed to choose an immutable first-observation reference locally.
    tracking_rows=(await db.execute(select(WorkoutSession.id,WorkoutSession.client_uuid,WorkoutSession.started_at,
        WorkoutSession.analytics_snapshot,WorkoutSessionSet,WorkoutSessionExercise.exercise_id,
        Exercise.source,Exercise.main_muscle_group,Exercise.secondary_muscle_groups,Exercise.fatigue_tier).select_from(WorkoutSessionSet).join(
        WorkoutSessionExercise,WorkoutSessionSet.workout_session_exercise_id==WorkoutSessionExercise.id).join(
        WorkoutSession,WorkoutSessionExercise.workout_session_id==WorkoutSession.id).join(
        Exercise,WorkoutSessionExercise.exercise_id==Exercise.id).where(
        WorkoutSession.app_user_id==owner_id,WorkoutSession.started_at<=now))).all()
    tracking=[]; active_rows=[]; legacy_count=0; legacy_historical_count=0
    for workout_id,uuid,at,analytics,fact,exercise_id,source,main,secondary,tier in tracking_rows:
        is_active=(active_workout_id is not None and workout_id==active_workout_id) or (active_workout_uuid is not None and uuid==active_workout_uuid)
        if active_snapshot and is_active: continue
        if fact.performance_snapshot is None and at>=now-timedelta(days=DEFAULT_PARAMS.window_days) and is_working_row(fact):
            legacy_count+=1
            if not is_active: legacy_historical_count+=1
        if is_active:
            covered.append(fact.client_uuid or f'server:{fact.id}')
            if is_working_row(fact) and fact.weight is not None and fact.reps is not None:
                impulse=core.SetImpulse(at,float(fact.weight),fact.reps,effort_to_rir(fact.effort_level),to_system_key(main) or main,
                    tuple(to_system_key(m) or m for m in secondary or []),int(tier or 2))
                loaded.impulses.append(impulse);active.append({**asdict(impulse),'at':at.isoformat()})
        if fact.performance_snapshot is not None:
            event=dict(at=at.isoformat(),client_uuid=fact.client_uuid or f'server:{fact.id}',exercise_id=exercise_id,exercise_source=source,
                performance_snapshot=fact.performance_snapshot,performance_revision=fact.performance_revision,analytics_load_snapshot=fact.analytics_load_snapshot,
                analytics_snapshot=analytics,set_type=fact.set_type,parent_set_id=fact.parent_set_id,is_anomalous=fact.is_anomalous,is_completed=fact.is_completed,
                main_muscle_group=main,secondary_muscle_groups=secondary or [],fatigue_tier=tier or 2,
                weight=None if fact.weight is None else float(fact.weight),reps=fact.reps,effort_level=fact.effort_level)
            (active_rows if is_active else tracking).append(event)
    references=(await db.scalars(select(ExerciseLoadReference).where(ExerciseLoadReference.owner==owner_id))).all()
    if active_snapshot:
        started=active_snapshot.get('started_at') or now
        if isinstance(started,str): started=datetime.fromisoformat(started.replace('Z','+00:00'))
        exercises=(await db.scalars(select(Exercise).where(Exercise.id.in_([r['exercise_id'] for r in active_snapshot.get('exercises',[])]),
            (Exercise.app_user_id.is_(None)) | (Exercise.app_user_id==owner_id)))).all()
        by_id={e.id:e for e in exercises}
        seen=set()
        for row in active_snapshot.get('exercises',[]):
            if row.get('deleted'): continue
            e=by_id[row['exercise_id']]
            for raw in row.get('sets',[]):
                if raw.get('deleted') or raw['client_uuid'] in seen: continue
                seen.add(raw['client_uuid']); covered.append(raw['client_uuid'])
                fact=normalize_working_fact({**raw,'anomalous':raw.get('anomalous',raw.get('is_anomalous',False))})
                effective=SimpleNamespace(performance_snapshot=raw.get('performance_snapshot'),parent_set_id=fact['parent_client_uuid'],
                    set_type=fact['set_type'],is_anomalous=fact['anomalous'],is_completed=fact['state']=='performed')
                admitted=is_working_row(effective) and now-timedelta(days=DEFAULT_PARAMS.window_days)<=started<=now
                if admitted and effective.performance_snapshot is None: legacy_count+=1
                if raw.get('performance_snapshot'):
                    active_rows.append(dict(at=started.isoformat(),client_uuid=raw['client_uuid'],exercise_id=e.id,exercise_source=e.source,
                        performance_snapshot=raw['performance_snapshot'],performance_revision=raw.get('performance_revision',0),analytics_load_snapshot=raw.get('analytics_load_snapshot'),
                        analytics_snapshot=active_snapshot.get('analytics_snapshot'),set_type=raw.get('set_type','normal'),parent_set_id=raw.get('parent_client_uuid'),
                        is_anomalous=raw.get('is_anomalous',False),is_completed=fact['state']=='performed',main_muscle_group=e.main_muscle_group,
                        secondary_muscle_groups=e.secondary_muscle_groups or [],fatigue_tier=e.fatigue_tier or 2,
                        weight=raw.get('weight'),reps=raw.get('reps'),effort_level=raw.get('effort_level')))
                if not admitted: continue
                if not legacy_scalar_eligible(raw.get('performance_snapshot')):
                    incomplete.append('fatigue_tracking_input_required'); continue
                if raw.get('weight') is None or raw.get('reps') is None: continue
                impulse=core.SetImpulse(started,float(raw['weight']),raw['reps'],effort_to_rir(raw.get('effort_level')),
                    to_system_key(e.main_muscle_group) or e.main_muscle_group,
                    tuple(to_system_key(m) or m for m in e.secondary_muscle_groups or []),int(e.fatigue_tier or 2))
                loaded.impulses.append(impulse); active.append({**asdict(impulse),'at':started.isoformat()})
    report=await _compute_legacy_readiness(db,owner_id,now,loaded=loaded)
    fatigued=sorted(m for m,r in report.muscular.items() if r.band=='fatigued')
    # Match compute_readiness's existing unsupported-observation guard; never
    # silently treat a time/steps/bodyweight observation as scalar kg*reps.
    admitted_tracking=_replacement_tracking_events(owner_id,tracking+active_rows,now=now,legacy_count=legacy_count)
    if any(not e.legacy_compatible or e.impulse.mechanical.status!='complete' or e.approximate for e in admitted_tracking.events):
        incomplete.append('fatigue_tracking_input_required');fatigued=[]
    if report.confidence==CONFIDENCE_COLD_START: incomplete.append('fatigue_insufficient_history')
    if fatigue_mode()=='active':
        summary=summarize_tracking_events(admitted_tracking,now=now)
        if any(v is None for v in summary.muscles.values()): incomplete.append('fatigue_muscle_coverage_incomplete')
        fatigued=[]
        for m,value in summary.muscles.items():
            if value is None: continue
            events=[(e.at,e.impulse.muscle_au[m]) for e in admitted_tracking.events if m in e.impulse.muscle_au]
            days=min(DEFAULT_PARAMS.window_days,(now.date()-min(at.date() for at,_ in events)).days+1)
            if core.readiness_z(_daily_series(events,48.,now,days),DEFAULT_PARAMS,tau_hours=48.).band=='fatigued': fatigued.append(m)
        if admitted_tracking.legacy_count:
            fatigued=[];incomplete.append('fatigue_mixed_legacy_scale')
    from api.services.progression.params import EFFORT_TO_RIR
    for event in tracking+active_rows:
        main=to_system_key(event['main_muscle_group'])
        roles={to_system_key(m):'secondary' for m in event['secondary_muscle_groups'] if to_system_key(m)}
        if main: roles[main]='main'
        event['muscle_roles']=roles
    return dict(model_version=MODEL_VERSION,as_of=now.isoformat(),historical_events=historical,
        params=asdict(DEFAULT_PARAMS),mode=fatigue_mode(),effort_to_rir=EFFORT_TO_RIR,tracking_nonreps_internal=7.5,
        legacy_historical_count=legacy_historical_count,
        active_workout_uuid=active_workout_uuid,covered_active_fact_ids=sorted(covered),active_events=active,
        completeness=sorted(set(incomplete)),fatigued_muscles=sorted(fatigued),tracking_model_version=TRACKING_MODEL_VERSION,
        tracking_historical_events=tracking,tracking_active_events=active_rows,
        references=[{c.key:getattr(r,c.key) for c in r.__table__.columns if c.key!='owner'} for r in references])


def _replacement_tracking_events(owner_id, rows, *, now, legacy_count):
    """Adapt replay rows to the existing admitted-event and coverage contracts.

    Regions are unused by replacement muscle guidance; no regional reference
    capture is needed. Target muscles remain attached when dose is unknown.
    """
    from types import SimpleNamespace
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    from api.schemas.analytics_context import WorkoutAnalyticsSnapshot
    from api.services.volume.measure import is_working_row, contribution
    from .tracking import tracking_impulse
    loaded=TrackingFatigueEvents(owner_id,TRACKING_MODEL_VERSION,legacy_count=legacy_count)
    for raw in rows:
        at=datetime.fromisoformat(raw['at'])
        if not now-timedelta(days=DEFAULT_PARAMS.window_days)<=at<=now or not is_working_row(SimpleNamespace(**raw)): continue
        saved=TrackingSetSnapshot.model_validate(raw['performance_snapshot'])
        analytics=WorkoutAnalyticsSnapshot.model_validate(raw['analytics_snapshot']) if raw['analytics_snapshot'] else None
        muscles={k:v.effective for k,v in contribution(raw['main_muscle_group'],raw['secondary_muscle_groups'],1).items()}
        impulse=tracking_impulse(saved,analytics.body_mass if analytics else None,int(raw['fatigue_tier']),muscles,load_context=raw['analytics_load_snapshot'])
        profile=saved.profile;actual=saved.result;load=actual.load
        compatible=bool(profile.metric=='reps' and profile.load_family=='external' and profile.weight_basis=='total'
            and load is not None and load.mode=='external_weight' and load.weight_kg>0 and actual.actual_reps is not None
            and raw['is_completed'] is True and raw.get('weight') is not None and float(raw['weight'])==load.weight_kg
            and raw.get('reps')==actual.actual_reps and raw.get('effort_level')==actual.effort_level)
        scope=(raw['exercise_source'],raw['exercise_id'],saved.equipment_context.physical_key)
        loaded.events.append(TrackingFatigueEvent(at,impulse,(),raw['performance_revision'],scope,tuple(muscles),profile.metric!='reps',compatible))
    return loaded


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


async def _compute_legacy_readiness(
    db: AsyncSession,
    app_user_id: int,
    now: datetime | None = None,
    p: FatigueParams = DEFAULT_PARAMS,
    *, loaded: _Loaded | None = None,
) -> ReadinessReport:
    now = now or datetime.now(timezone.utc)
    loaded = loaded if loaded is not None else await _load(db, app_user_id, now, p)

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

# This switch is explicit and validated; absence retains the deployed scale.
def fatigue_mode() -> str:
    import os
    mode = os.environ.get('P111_FATIGUE_MODE', 'legacy')
    if mode not in {'legacy', 'shadow', 'active'}:
        raise ValueError('Invalid P111_FATIGUE_MODE')
    return mode


@dataclass(frozen=True)
class TrackingFatigueEvent:
    at: datetime
    impulse: object
    regions: tuple
    source_revision: int
    scope: tuple
    muscles: tuple[str, ...]
    approximate: bool
    legacy_compatible: bool


@dataclass
class TrackingFatigueEvents:
    owner_id: int
    model_version: str
    events: list[TrackingFatigueEvent] = field(default_factory=list)
    legacy_count: int = 0
    recovery_history: list[RecoveryObservation] = field(default_factory=list)


@dataclass(frozen=True)
class TrackingFatigueSummary:
    model_version: str
    systemic: float | None
    muscles: dict[str, float | None]
    mechanical: object
    regions: tuple
    quality: dict
    comparability: object
    comparison_identity: dict


async def load_tracking_events(db, owner_id: int, *, now: datetime,
                               model_version: str, recovery_only: bool = False) -> TrackingFatigueEvents:
    """Full admitted saved history supplies fixed references; no journal lookup.

    The query intentionally has no lower bound. References must be selected from
    all compatible history, including observations older than the display window.
    The caller owns the transaction containing reference CAS inserts.
    """
    from uuid import UUID
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    from api.schemas.analytics_context import WorkoutAnalyticsSnapshot
    from api.services.volume.measure import is_working_row, contribution
    from .tracking import tracking_impulse
    from .regional import regional_impulse, reference_load_kg
    from .regional_repository import ReferenceContext, ReferenceCandidate, get_or_capture_reference, sled_catalog_reference
    if model_version != TRACKING_MODEL_VERSION:
        raise ValueError('Unsupported tracking fatigue model')
    stmt = (select(WorkoutSession.id, WorkoutSession.app_user_id.label('owner_id'),
        WorkoutSession.started_at, WorkoutSession.import_source, WorkoutSession.analytics_snapshot,
        WorkoutSessionSet.client_uuid.label('set_uuid'), WorkoutSessionSet.id.label('set_id'),
        WorkoutSessionSet.performance_snapshot, WorkoutSessionSet.performance_revision,
        WorkoutSessionSet.analytics_load_snapshot, WorkoutSessionSet.set_type,
        WorkoutSessionSet.weight, WorkoutSessionSet.reps, WorkoutSessionSet.effort_level,
        WorkoutSessionSet.parent_set_id, WorkoutSessionSet.is_anomalous, WorkoutSessionSet.is_completed,
        Exercise.id.label('exercise_id'), Exercise.source.label('exercise_source'),
        Exercise.main_muscle_group, Exercise.secondary_muscle_groups, Exercise.fatigue_tier)
        .select_from(WorkoutSessionSet)
        .join(WorkoutSessionExercise, WorkoutSessionSet.workout_session_exercise_id == WorkoutSessionExercise.id)
        .join(WorkoutSession, WorkoutSessionExercise.workout_session_id == WorkoutSession.id)
        .join(Exercise, WorkoutSessionExercise.exercise_id == Exercise.id)
        .where(WorkoutSession.app_user_id == owner_id, WorkoutSession.started_at <= now))
    result = TrackingFatigueEvents(owner_id, model_version)
    admitted = []
    candidates = {}
    for row in (await db.execute(stmt)).all():
        if row.owner_id != owner_id or row.started_at > now or not is_working_row(row):
            continue
        muscles = {k:v.effective for k,v in contribution(row.main_muscle_group,
            row.secondary_muscle_groups,1).items()}
        if row.performance_snapshot is None:
            result.recovery_history.append(legacy_observation(row.started_at,row.reps,
                row.effort_level,int(row.fatigue_tier or 2),muscles,DEFAULT_PARAMS))
            if row.started_at >= now - timedelta(days=DEFAULT_PARAMS.window_days):
                result.legacy_count += 1
            continue
        snapshot = TrackingSetSnapshot.model_validate(row.performance_snapshot)
        saved = WorkoutAnalyticsSnapshot.model_validate(row.analytics_snapshot) if row.analytics_snapshot else None
        mass = saved.body_mass if saved else None
        recovery_impulse = tracking_impulse(snapshot,mass,int(row.fatigue_tier or 2),muscles,
            load_context=row.analytics_load_snapshot)
        result.recovery_history.append(RecoveryObservation(row.started_at,
            recovery_impulse.systemic_au,recovery_impulse.muscle_au,tuple(muscles),'canonical',
            tuple(recovery_impulse.quality.reason_codes)+
            (('default_effort',) if snapshot.result.effort_source!='user' else ())))
        if recovery_only:
            continue
        # Saved capture was validated against local workout date by P1-08.
        context = ReferenceContext(row.exercise_source, row.exercise_id,
                                   snapshot.equipment_context.physical_key, model_version)
        load = reference_load_kg(snapshot, mass, load_context=row.analytics_load_snapshot)
        group = candidates.setdefault(context, [])
        if load is not None and load > 0:
            # Server ids are stable when older imported rows have no client UUID.
            uid = UUID(row.set_uuid) if row.set_uuid else UUID(int=row.set_id)
            group.append(ReferenceCandidate(load, uid, row.started_at))
        admitted.append((row, snapshot, mass, context))
    references = {}
    for context, history in candidates.items():
        references[context] = await get_or_capture_reference(db, owner_id, context, history)
    for row, snapshot, mass, context in admitted:
        if row.started_at < now - timedelta(days=DEFAULT_PARAMS.window_days):
            continue
        muscles = {k: v.effective for k,v in contribution(row.main_muscle_group,
                    row.secondary_muscle_groups, 1).items()}
        impulse = tracking_impulse(snapshot, mass, int(row.fatigue_tier or 2), muscles,
                                   load_context=row.analytics_load_snapshot)
        p = snapshot.profile
        # Exact immutable saved catalog-model identity approved for model v1.
        requirements = p.equipment_requirements
        sled_equipped = ('sled' in requirements if isinstance(requirements,tuple) else
            any(any(item.code == 'sled' for item in group.any_of) for group in requirements.all_of))
        verified_sled = (p.source == 'p111_verified_catalog' and p.revision == 1
            and p.pattern_variant in {'sled_push','sled_drag'} and p.metric == 'steps'
            and p.weight_basis == 'plates_only' and p.load_family == 'external' and sled_equipped)
        reference = (sled_catalog_reference(p.pattern_variant,context.physical_key,model_version)
                     if verified_sled else references[context])
        regions = regional_impulse(snapshot, None, reference, mass,
                                   observed_at=row.started_at, load_context=row.analytics_load_snapshot)
        band = snapshot.result.load.band if snapshot.result.load else None
        p = snapshot.profile
        scope = (row.exercise_source, row.exercise_id, context.physical_key, p.metric,
                 p.load_family, p.weight_basis, p.implement_count,
                 (str(band.set_id), str(band.band_id), band.order_revision) if band else None,
                 tuple(sorted(muscles)), int(row.fatigue_tier or 2),
                 p.source, p.revision, p.pattern_variant)
        # New B eligibility is independent of the legacy scalar representation.
        # Legacy uses scalar kg as the whole load: bodyweight/addition/assistance
        # projections do not represent full accounting mass, even with complete B.
        actual = snapshot.result
        load = actual.load
        legacy_compatible = bool(
            p.metric == 'reps' and p.load_family == 'external' and p.weight_basis == 'total'
            and load is not None and load.mode == 'external_weight' and load.weight_kg > 0
            and actual.actual_reps is not None and row.is_completed is True
            and row.weight is not None and float(row.weight) == load.weight_kg
            and row.reps == actual.actual_reps and row.effort_level == actual.effort_level)
        result.events.append(TrackingFatigueEvent(row.started_at, impulse, regions,
            row.performance_revision, scope, tuple(muscles), p.metric != 'reps', legacy_compatible))
    return result


def summarize_tracking_events(loaded: TrackingFatigueEvents, *, now: datetime) -> TrackingFatigueSummary:
    from .tracking import aggregate_mechanical
    from .regional import aggregate_regional
    from api.services.readiness.types import FatigueComparability
    lower = now - timedelta(days=DEFAULT_PARAMS.window_days)
    events = [e for e in loaded.events if lower <= e.at <= now]
    if loaded.model_version != TRACKING_MODEL_VERSION or any(
            e.impulse.model_version != loaded.model_version for e in events):
        raise ValueError('Mixed fatigue model versions')
    known = [e for e in events if e.impulse.systemic_au is not None]
    systemic = (core.decay([(e.at,e.impulse.systemic_au) for e in known],36.,now)
                if events and len(known)==len(events) else None)
    muscles = {}
    muscle_status = {}
    muscle_history_days = {}
    for muscle in sorted({m for e in events for m in e.muscles}):
        own = [e for e in events if muscle in e.muscles]
        complete = all(muscle in e.impulse.muscle_au for e in own)
        muscles[muscle] = core.decay([(e.at,e.impulse.muscle_au[muscle]) for e in own],48.,now) if complete else None
        muscle_status[muscle] = 'complete' if complete else 'partial'
        muscle_history_days[muscle] = (now.date()-min(e.at.date() for e in own)).days+1
    mechanical = aggregate_mechanical([replace(e.impulse.mechanical,
        value=core.decay([(e.at,e.impulse.mechanical.value)],84.,now))
        if e.impulse.mechanical.value is not None else e.impulse.mechanical for e in events])
    regions = aggregate_regional([(e.at,r) for e in events for r in e.regions],now,lower_bound=lower)
    channel_a = 'no_history' if not events else 'complete' if len(known)==len(events) else 'partial' if known else 'unavailable'
    channel_c = ('no_history' if not regions else 'complete' if all(r.profile_known and r.intensity_known and r.value_cu is not None for r in regions)
                 else 'partial' if any(r.value_cu is not None for r in regions) else 'unavailable')
    channels = {'A':channel_a,'B':mechanical.status,'C':channel_c}
    scopes = sorted({e.scope for e in events},key=repr)
    contexts = {}
    for scope in scopes:
        contexts.setdefault(scope[:2],set()).add(scope[2:])
    reasons = []
    if any(len(x)>1 for x in contexts.values()): reasons.append('changed_context')
    if loaded.legacy_count: reasons.append('mixed_legacy_scale')
    if not events or (now.date()-min(e.at.date() for e in events)).days+1 < DEFAULT_PARAMS.cold_start_days:
        reasons.append('insufficient_history')
    if channel_a != 'complete' or mechanical.status != 'complete': reasons.append('incomplete_coverage')
    status = 'comparable' if not reasons else 'insufficient'
    identity = dict(owner_id=loaded.owner_id,model_version=loaded.model_version,
                    units='AU',scopes=json.loads(json.dumps(scopes)),channels={'A':channel_a,'B':mechanical.status})
    quality = dict(total=len(events),legacy_count=loaded.legacy_count,
        effort_user=sum(e.impulse.quality.effort_source=='user' for e in events),
        effort_default=sum(e.impulse.quality.effort_source=='mode_default' for e in events),
        approximate=sum(e.approximate for e in events),
        dose_sources=[e.impulse.quality.dose_source for e in events],
        muscle_coverage=muscle_status,muscle_history_days=muscle_history_days,
        regional_coverage={r.region:('complete' if r.profile_known and r.intensity_known and r.value_cu is not None else 'incomplete') for r in regions},
        source_revisions=[e.source_revision for e in events])
    return TrackingFatigueSummary(loaded.model_version,systemic,muscles,mechanical,regions,quality,
        FatigueComparability(channels,{'current':status,'baseline':'not_checked'},tuple(reasons),not reasons),identity)

async def compute_readiness(db, app_user_id: int, now: datetime | None = None,
                            p: FatigueParams = DEFAULT_PARAMS, *,
                            recovery_view: bool = False) -> ReadinessReport:
    now = now or datetime.now(timezone.utc)
    mode = fatigue_mode()
    legacy = await _compute_legacy_readiness(db, app_user_id, now, p)
    loaded = await load_tracking_events(db, app_user_id, now=now, model_version=TRACKING_MODEL_VERSION)
    summary = summarize_tracking_events(loaded, now=now)
    if mode != 'active':
        unsupported = any(not e.legacy_compatible or e.impulse.mechanical.status != 'complete'
                          or e.approximate for e in loaded.events)
        if unsupported:
            legacy = replace(legacy, confidence=CONFIDENCE_LOW,
                systemic=replace(legacy.systemic,z=None,band='unknown',recovery_hours=None),
                muscular={m:replace(r,z=None,band='unknown',recovery_hours=None) for m,r in legacy.muscular.items()},
                mechanical=replace(legacy.mechanical,z=None,band='unknown',recovery_hours=None))
        return replace(legacy,tracking=summary if mode=='shadow' else None,
                       can_postpone_deload=not loaded.events)
    # A supplies active guidance. B and C never enter this scalar or triggers.
    if not recovery_view:
        # Automation retains its canonical-only observation/coverage contract.
        events = [e for e in loaded.events if e.impulse.systemic_au is not None]
        days = min(p.window_days,(now.date()-min(e.at.date() for e in events)).days+1) if events else 0
        sys_events = [(e.at,e.impulse.systemic_au) for e in events]
        systemic = core.readiness_z(_daily_series(sys_events,36.,now,days),p,tau_hours=36.)
        if summary.comparability.channels['A'] != 'complete' or loaded.legacy_count:
            systemic = replace(systemic,z=None,band='unknown',recovery_hours=None)
        muscular = {}
        for muscle,value in summary.muscles.items():
            own = [(e.at,e.impulse.muscle_au[muscle]) for e in events if muscle in e.impulse.muscle_au]
            own_days = min(p.window_days,(now.date()-min(at.date() for at,_ in own)).days+1) if own else 0
            ready = core.readiness_z(_daily_series(own,48.,now,own_days),p,tau_hours=48.)
            if value is None or loaded.legacy_count: ready=replace(ready,z=None,band='unknown',recovery_hours=None)
            muscular[muscle]=ready
        return replace(legacy,model_version=TRACKING_MODEL_VERSION,systemic=systemic,
            muscular=muscular,mechanical=replace(legacy.mechanical,z=None,band='unknown',recovery_hours=None),
            progression=core.ewma_progression(_daily_bins(sys_events,now,p.window_days),p),tracking=summary,
            confidence=CONFIDENCE_NORMAL if systemic.z is not None else CONFIDENCE_COLD_START,
            can_postpone_deload=summary.comparability.can_postpone_deload)
    observations = loaded.recovery_history or [RecoveryObservation(e.at,e.impulse.systemic_au,
        e.impulse.muscle_au,e.muscles,'canonical',e.impulse.quality.reason_codes) for e in loaded.events]
    recovery,systemic,muscular = estimate_recovery(observations,now,p)
    sys_events = [(o.at,o.systemic_au) for o in observations
        if o.systemic_au is not None and now-timedelta(days=p.window_days)<=o.at<=now]
    mechanical = replace(legacy.mechanical,z=None,band='unknown',recovery_hours=None)
    progression = core.ewma_progression(_daily_bins(sys_events,now,p.window_days),p)
    return replace(legacy,model_version=TRACKING_MODEL_VERSION,systemic=systemic,
        muscular=muscular,mechanical=mechanical,progression=progression,tracking=summary,
        recovery=recovery,
        confidence=(CONFIDENCE_COLD_START if systemic.z is None else
            CONFIDENCE_LOW if recovery.reasons or recovery.state!='ready' else CONFIDENCE_NORMAL),
        can_postpone_deload=summary.comparability.can_postpone_deload)
