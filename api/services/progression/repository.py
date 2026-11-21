"""Единственное место в пакете, которое знает про SQLAlchemy.

Ядро движка работает с dataclasses и ничего не знает про БД. Здесь —
загрузка истории, сборка контекста, сохранение предписания и обновление
кэша состояния.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import math
from typing import Any, Optional, Sequence

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.services.progression import params
from api.services.progression.metrics import effort_to_rir
from api.services.progression.rounding import step_kg
from api.services.progression.state import rebuild_state
from api.services.readiness.repository import build_exercise_target
from api.services.readiness.types import ReadinessVerdict
from api.services.readiness.verdict import level_for_exercise
from api.services.progression.types import (
    ENGINE_VERSION,
    ExerciseHistory,
    Prescription,
    ProgressionState,
    SchemeContext,
    SessionFact,
    SetFact,
    SetPrescription,
)
from api.services.load_context import EffectiveLoadContext
from api.services.models import (
    AppUserMesocycle,
    AppUserProfile,
    Exercise,
    MesocyclePhase,
    UserExerciseProgressionState,
    WorkoutSession,
    WorkoutSessionExercise,
    WorkoutSessionSet,
)

HISTORY_LIMIT = 12

# Effort_tier фазы, при котором сессия — разгрузочная (rebuild_state не
# засчитывает такие сессии в счёт застоя). Строковый литерал, а не число —
# под Global Constraint "магических чисел" не подпадает; тот же литерал уже
# используется в reduction.py (ctx.phase_effort_tier == "deload").
DELOAD_EFFORT_TIER = "deload"


def _phase_effort_tier_stmt(
    mesocycle_user_ids: Sequence[int], phase_number: Optional[int] = None
):
    """Общий JOIN-запрос AppUserMesocycle -> MesocyclePhase по номеру фазы.

    WorkoutSession.mesocycle_phase — это НОМЕР фазы (int), а не её название
    (см. api/services/models.py). Строковый effort_tier ("deload"/"easy"/...)
    лежит в MesocyclePhase и достаётся так:
    WorkoutSession.app_user_mesocycle_id -> AppUserMesocycle.mesocycle_id ->
    MesocyclePhase.mesocycle_id, MesocyclePhase.phase_number == workout.mesocycle_phase.

    Загрузка через selectinload/relationship тут не подходит: связь между
    WorkoutSession и конкретной MesocyclePhase — не FK, а совпадение
    (mesocycle_id, phase_number), поэтому это не путь релейшнов, а join по
    столбцам. Единственное место, которое строит этот JOIN (P0-06 C2 —
    ранее он был продублирован в _load_deload_map и в
    workouts.py::get_exercise_autoprogression); обе точки теперь используют
    эту функцию — напрямую (_load_deload_map, батчем) или через
    resolve_phase_effort_tier. Это про сам JOIN, а не про то, что все
    потребители resolve_phase_effort_tier уже перешли на снимок блока —
    вызывающий код обязан отдельно передать training_block_id (P0-08).
    """
    stmt = (
        select(
            AppUserMesocycle.id,
            MesocyclePhase.phase_number,
            MesocyclePhase.effort_tier,
        )
        .join(
            MesocyclePhase,
            MesocyclePhase.mesocycle_id == AppUserMesocycle.mesocycle_id,
        )
        .where(AppUserMesocycle.id.in_(mesocycle_user_ids))
    )
    if phase_number is not None:
        stmt = stmt.where(MesocyclePhase.phase_number == phase_number)
    return stmt


async def _load_deload_map(
    session: AsyncSession, workouts: Sequence[WorkoutSession]
) -> dict[int, str]:
    """effort_tier фазы для каждой сессии истории (ключ — WorkoutSession.id).

    P0-08: снимок блока приоритетнее шаблона — той же причине, что и в
    resolve_phase_effort_tier. Сессия, проведённая во вставленную (не
    входящую в шаблон) фазу разгрузки, хранит training_block_id; join по
    паре (app_user_mesocycle_id, phase_number) с шаблонным MesocyclePhase
    для такой фазы не находит строку вовсе (в шаблоне её нет), и без этого
    фолбэка is_deload молча остался бы False — rebuild_state засчитал бы
    честную разгрузку в счёт застоя.

    Ключ результата — WorkoutSession.id, а не пара (app_user_mesocycle_id,
    phase_number): у сессий со снимком блока номер фазы не обязан однозначно
    резолвиться через шаблон (вставленных фаз в шаблоне нет), а разные
    сессии той же пары могут иметь разные training_block_id (блок мог
    измениться между тренировками) — только per-сессионный ключ это не путает.

    Батчим два доп. запроса на всю историю сразу (один по блокам, один по
    шаблону) — иначе на каждую из HISTORY_LIMIT сессий пришлось бы делать
    свой join/select (N+1 запросов на каждую загрузку истории).
    """
    if not workouts:
        return {}

    from api.services.models import TrainingBlock
    from api.services.periodization.phases import from_json, tier_for

    block_ids = {w.training_block_id for w in workouts if w.training_block_id is not None}
    blocks_by_id: dict[int, TrainingBlock] = {}
    if block_ids:
        rows = (
            await session.execute(
                select(TrainingBlock).where(TrainingBlock.id.in_(block_ids))
            )
        ).scalars().all()
        blocks_by_id = {b.id: b for b in rows}

    # Шаблон нужен только тем сессиям, у которых нет блока (или блок не
    # нашёлся, например уже удалён) — для остальных достаточно снимка.
    template_pairs = {
        (w.app_user_mesocycle_id, w.mesocycle_phase)
        for w in workouts
        if w.app_user_mesocycle_id is not None
        and w.mesocycle_phase is not None
        and (w.training_block_id is None or w.training_block_id not in blocks_by_id)
    }
    template_map: dict[tuple[int, int], str] = {}
    if template_pairs:
        mesocycle_user_ids = {p[0] for p in template_pairs}
        stmt = _phase_effort_tier_stmt(mesocycle_user_ids)
        rows = (await session.execute(stmt)).all()
        template_map = {
            (app_user_mesocycle_id, phase_number): effort_tier
            for app_user_mesocycle_id, phase_number, effort_tier in rows
        }

    result: dict[int, str] = {}
    for w in workouts:
        tier: Optional[str] = None
        if (
            w.training_block_id is not None
            and w.mesocycle_phase is not None
            and w.training_block_id in blocks_by_id
        ):
            tier = tier_for(from_json(blocks_by_id[w.training_block_id].phases), w.mesocycle_phase)
        if tier is None and w.app_user_mesocycle_id is not None and w.mesocycle_phase is not None:
            tier = template_map.get((w.app_user_mesocycle_id, w.mesocycle_phase))
        if tier is not None:
            result[w.id] = tier
    return result


async def resolve_phase_effort_tier(
    session: AsyncSession,
    app_user_mesocycle_id: Optional[int],
    mesocycle_phase: Optional[int],
    default: str = "medium",
    training_block_id: Optional[int] = None,
) -> str:
    """effort_tier ТЕКУЩЕЙ фазы. Снимок блока приоритетнее шаблона (P0-08).

    Единая точка резолва фазы для всех пишущих путей движка (P0-06 C2):
    добавление упражнения, завершение сессии, создание сессии из плана.
    Без неё build_context(..., phase_effort_tier=...) получает дефолт
    "medium" на каждом пишущем пути, и правило deload_phase (reduction.py) и
    слой 2 resolve_scheme (силовая фаза -> percent_1rm) — мёртвый код,
    несмотря на то что read-only /autoprogression считает по настоящей фазе.

    Приоритет обязателен: досрочная разгрузка живёт ТОЛЬКО в снимке блока и в
    шаблоне отсутствует. Читая шаблон, резолвер вернул бы прежний tier, правило
    deload_phase не сработало бы, а percent_1rm взяла бы не ту строку
    PERCENT_TABLE — то есть вес продолжил бы расти в неделю разгрузки.

    Фолбэк на шаблон сохраняет всю историю: у сессий, созданных до P0-08,
    training_block_id пуст, и путь остаётся прежним.

    default="medium" — тот же дефолт, что был у build_context(phase_effort_tier)
    и раньше жил в вызывающем коде по всей кодовой базе; здесь он один.
    """
    if training_block_id is not None and mesocycle_phase is not None:
        from api.services.models import TrainingBlock
        from api.services.periodization.phases import from_json, tier_for

        block = (
            await session.execute(
                select(TrainingBlock).where(TrainingBlock.id == training_block_id)
            )
        ).scalars().first()
        if block is not None:
            tier = tier_for(from_json(block.phases), mesocycle_phase)
            if tier is not None:
                return tier

    if app_user_mesocycle_id is None or mesocycle_phase is None:
        return default
    stmt = _phase_effort_tier_stmt([app_user_mesocycle_id], phase_number=mesocycle_phase)
    row = (await session.execute(stmt)).first()
    return row.effort_tier if row is not None else default


def _matches_load_context(row: WorkoutSessionSet, context: EffectiveLoadContext) -> bool:
    snapshot = row.load_snapshot
    return (
        row.load_mode == context.mode
        and (str(row.gym_profile_id) if row.gym_profile_id is not None else None)
        == (str(context.gym_id) if context.gym_id is not None else None)
        and (str(row.setup_id) if row.setup_id is not None else None)
        == (str(context.setup_id) if context.setup_id is not None else None)
        and isinstance(snapshot, dict)
        and snapshot.get("weight_basis") == context.weight_basis
    )


def _parse_shown_target(raw: Any) -> SetPrescription | None:
    """Ignore partial or nonfinite historical JSON rather than invent a goal."""
    if not isinstance(raw, dict):
        return None
    try:
        required = ("set_number", "rep_min", "rir")
        if any(isinstance(raw[key], bool) for key in required):
            return None
        target = SetPrescription.from_dict(raw)
        if target.set_number < 1 or target.rep_min < 1 or target.rir < 0:
            return None
        if target.rep_max is not None and (isinstance(raw["rep_max"], bool) or target.rep_max < target.rep_min):
            return None
        if target.weight_kg is not None and (
            isinstance(raw["weight_kg"], bool)
            or not math.isfinite(target.weight_kg)
            or target.weight_kg < 0
        ):
            return None
        if target.kind not in ("normal", "amrap", "backoff"):
            return None
        return target
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


def _parse_shown_reps(raw: Any) -> int | None:
    target = _parse_shown_target(raw)
    if target is None or target.kind == "amrap" or target.rep_max is None:
        return None
    execution = raw.get("execution")
    selected = execution.get("suggested_reps") if isinstance(execution, dict) else None
    if isinstance(selected, int) and not isinstance(selected, bool) and target.rep_min <= selected <= target.rep_max:
        return selected
    return None


async def load_history(
    session: AsyncSession,
    app_user_id: int,
    exercise_id: int,
    limit: int = HISTORY_LIMIT,
    load_context: EffectiveLoadContext | None = None,
    fact_filter=None,
) -> ExerciseHistory:
    """Последние завершённые сессии с упражнением, от новой к старой."""
    stmt = (
        select(WorkoutSession)
        .join(
            WorkoutSessionExercise,
            WorkoutSessionExercise.workout_session_id == WorkoutSession.id,
        )
        .where(
            WorkoutSession.app_user_id == app_user_id,
            WorkoutSession.status == "finished",
            WorkoutSessionExercise.exercise_id == exercise_id,
        )
        .options(
            selectinload(WorkoutSession.exercises).selectinload(
                WorkoutSessionExercise.sets
            )
        )
        .order_by(WorkoutSession.finished_at.desc())
        .limit(limit)
    )
    def usable_rows(workout, matching=False):
        return [row for movement in workout.exercises if movement.exercise_id == exercise_id
                for row in movement.sets
                if row.is_completed and row.parent_set_id is None
                and (row.set_type or "normal") == "normal"
                and row.weight is not None and row.weight > 0
                and row.reps is not None and row.reps > 0 and not row.is_anomalous
                and (not matching or _matches_load_context(row, load_context))
                and (fact_filter is None or fact_filter(row))]

    base_stmt = stmt
    if load_context is not None:
        usable_set = select(1).select_from(WorkoutSessionSet).where(
            WorkoutSessionSet.workout_session_exercise_id == WorkoutSessionExercise.id,
            WorkoutSessionSet.is_completed.is_(True),
            WorkoutSessionSet.parent_set_id.is_(None),
            WorkoutSessionSet.set_type == "normal",
            WorkoutSessionSet.is_anomalous.is_(False),
            WorkoutSessionSet.weight > 0,
            WorkoutSessionSet.reps > 0,
        )
        # Exclude unusable sessions before LIMIT, in both preference paths.
        base_stmt = stmt.where(exists(usable_set))
        matching_set = usable_set.where(
            WorkoutSessionSet.load_mode == load_context.mode,
            WorkoutSessionSet.gym_profile_id == load_context.gym_id,
            WorkoutSessionSet.load_snapshot["weight_basis"].as_string() == load_context.weight_basis,
        )
        matching_set = matching_set.where(
            WorkoutSessionSet.setup_id == load_context.setup_id
        )
        stmt = stmt.where(exists(matching_set))
        if fact_filter is not None:
            # A caller's Python compatibility predicate cannot be translated
            # into SQL. Apply LIMIT only after checking those candidate rows.
            stmt = stmt.limit(None)
            base_stmt = base_stmt.limit(None)
    workouts = (await session.execute(stmt)).scalars().unique().all()
    if load_context is not None and fact_filter is not None:
        workouts = [workout for workout in workouts if usable_rows(workout, matching=True)][:limit]
    fallback = False
    source_row = None
    if not workouts and load_context is not None:
        # Another machine supplies an explicit historical starting point,
        # never an inferred mechanical conversion. Keep only its latest
        # session and recorded variant so mixed modes cannot share anchors.
        candidates = (await session.execute(base_stmt)).scalars().unique().all()
        for workout in candidates:
            rows = usable_rows(workout)
            if rows:
                source_row = rows[-1]
                workouts = [workout]
                fallback = True
                break

    def selected(row):
        if load_context is None:
            return True
        if not fallback:
            return _matches_load_context(row, load_context)
        return (row.load_mode, row.gym_profile_id, row.setup_id,
                (row.load_snapshot or {}).get("weight_basis")) == (
                source_row.load_mode, source_row.gym_profile_id, source_row.setup_id,
                (source_row.load_snapshot or {}).get("weight_basis"))

    deload_map = await _load_deload_map(session, workouts)

    sessions: list[SessionFact] = []
    for workout in workouts:
        se = next(
            (e for e in workout.exercises if e.exercise_id == exercise_id), None
        )
        if se is None:
            continue

        # Compute before completion, validity, anomaly and variant filtering.
        normal_roots = [s for s in se.sets if (s.set_type or "normal") == "normal" and s.parent_set_id is None]
        ordinals = {s.id: ordinal for ordinal, s in enumerate(normal_roots, 1)}
        facts = tuple(
            SetFact(
                set_number=s.set_number,
                weight_kg=None if s.weight is None else float(s.weight),
                reps=0 if s.reps is None else int(s.reps),
                rir=effort_to_rir(s.effort_level),
                set_type=s.set_type or "normal",
                is_anomalous=bool(s.is_anomalous),
                shown_target=_parse_shown_target(s.shown_target_snapshot),
                shown_reps=_parse_shown_reps(s.shown_target_snapshot),
                working_ordinal=ordinals.get(s.id),
                # Existing client live targets use technical slots; original goals use working ordinals.
                prescription_set_number=s.set_number if se.live_prescription else ordinals.get(s.id),
            )
            for s in se.sets
            if s.is_completed and s.parent_set_id is None
            and selected(s)
            and (fact_filter is None or fact_filter(s))
        )

        # P0-11: показанная цель важнее обещанной. live_prescription
        # пишется клиентом после каждого подхода и содержит ровно то, что
        # человек видел; исходное prescription остаётся планом на старте
        # (write-once). Разбор обоих — по одному пути, включая деградацию
        # на мусоре: см. комментарий про P0-06 C3 над try ниже.
        raw = se.live_prescription or se.prescription

        # P0-06 C3: raw — JSONB, записанный write-once, без схемы на границе
        # ДО этого фикса (см. SyncPrescriptionSnapshot в api/schemas/sync.py
        # — валидация теперь есть на входе синка, но это не защищает от
        # строк, уже осевших в БД раньше, от прямых правок в консоли и
        # т.п.). from_dict() читает обязательные ключи без .get() и падает
        # KeyError на первом же мусоре — один такой session_exercise делает
        # загрузку истории (а с ней — добавление упражнения, завершение
        # тренировки, автопрогрессию) невозможной для ВСЕХ сессий с этим
        # упражнением сразу, и write-once не даёт это исправить перезаписью.
        # Разбор — не молчаливое глотание: решение — деградировать до "у
        # сессии нет предписания", это тот же путь, что и легитимный
        # raw is None (движок уйдёт в бутстрап e1rm_factor), а не 500 на
        # каждый запрос с этим упражнением.
        try:
            prescription = Prescription.from_dict(raw) if raw else None
        except (KeyError, TypeError, ValueError):
            prescription = None
        try:
            initial_prescription = (
                Prescription.from_dict(se.prescription) if se.prescription else None
            )
        except (KeyError, TypeError, ValueError):
            initial_prescription = None

        # P0-06, блокер 1 (принадлежность предписания упражнению): при
        # full_replace (см. api/routers/exercises.py, ветка без выполненных
        # подходов) строка WorkoutSessionExercise меняет exercise_id, но
        # prescription — write-once и остаётся от СТАРОГО упражнения.
        # persist_prescription штампует id упражнения, для которого
        # предписание посчитано, в basis["exercise_id"]. Если метка есть и
        # не совпадает с exercise_id, чью историю мы сейчас читаем, —
        # предписание принадлежит другому упражнению, и evaluate() не
        # должен сравнивать с ним факт (иначе упражнение без единой
        # тренировки в своей истории получит чужую цель, evaluate() погонит
        # снижение по чужому промаху, а _has_prescription_history() решит,
        # что бутстрап уже пройден). Деградируем так же, как при
        # неразбираемом JSON выше: считаем, что у сессии нет предписания.
        # Проверка общая для prescription и live_prescription — иначе live
        # стал бы обходной дорогой для чужой цели в обход этого же блокера.
        #
        # Обратная совместимость: у ВСЕХ предписаний, сохранённых до этого
        # фикса, метки в basis нет вовсе. Отсутствие метки — это НЕ признак
        # чужого предписания, а "принадлежность неизвестна" -> доверяем.
        # Если трактовать отсутствие метки как несовпадение, эта проверка
        # обнулит всю накопленную историю предписаний.
        if prescription is not None:
            owner_exercise_id = prescription.basis.get("exercise_id")
            if owner_exercise_id is not None and owner_exercise_id != exercise_id:
                prescription = None
        if initial_prescription is not None:
            owner_exercise_id = initial_prescription.basis.get("exercise_id")
            if owner_exercise_id is not None and owner_exercise_id != exercise_id:
                initial_prescription = None

        # For a requested variant, the targets actually shown with its sets
        # supersede the exercise-level write-once target, which may belong to
        # a different mode. Partial/old snapshots retain legacy fallback.
        working_facts = tuple(f for f in facts if f.set_type == "normal")
        if load_context is not None and working_facts and all(f.shown_target is not None for f in working_facts):
            targets = tuple(f.shown_target for f in working_facts)
            if prescription is not None:
                prescription = replace(prescription, sets=targets)
            else:
                prescription = Prescription(
                    scheme="double", sets=targets, reason_code="shown_target",
                    reason_text="", basis={"exercise_id": exercise_id},
                )
            # The original-goal guard must use this variant's recorded targets,
            # rather than an exercise-level goal from a different machine mode.
            initial_prescription = prescription

        effort_tier = deload_map.get(workout.id)
        sessions.append(
            SessionFact(
                session_id=workout.id,
                finished_at=workout.finished_at,
                prescription=prescription,
                sets=facts,
                is_deload=(effort_tier == DELOAD_EFFORT_TIER),
                initial_prescription=initial_prescription,
            )
        )

    source = {}
    if load_context is not None and sessions:
        if source_row is None:
            source_row = next((row for movement in workouts[0].exercises
                               if movement.exercise_id == exercise_id for row in movement.sets
                               if selected(row) and row.is_completed and row.parent_set_id is None
                               and (row.set_type or "normal") == "normal"), None)
        if source_row is not None:
            source = {"kind": "same_exercise" if fallback else "matching_context",
                      "session_id": sessions[0].session_id,
                      "load_mode": source_row.load_mode,
                      "gym_profile_id": str(source_row.gym_profile_id) if source_row.gym_profile_id else None,
                      "setup_id": str(source_row.setup_id) if source_row.setup_id else None,
                      "weight_basis": (source_row.load_snapshot or {}).get("weight_basis")}
    return ExerciseHistory(exercise_id=exercise_id, sessions=tuple(sessions), source=source)


def _days_since(history: ExerciseHistory) -> Optional[int]:
    for s in history.sessions:
        if s.finished_at is None:
            continue
        finished = s.finished_at
        if finished.tzinfo is None:
            finished = finished.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - finished).days
    return None


async def build_context(
    session: AsyncSession,
    session_exercise: WorkoutSessionExercise,
    app_user_id: int,
    experience_level: Optional[str],
    settings: Optional[dict[str, Any]],
    rep_range_source: str = params.REP_SOURCE_FALLBACK,
    phase_effort_tier: str = "medium",
    readiness: Optional[ReadinessVerdict] = None,
    load_context: EffectiveLoadContext | None = None,
    metric_history: dict | None = None,
) -> SchemeContext:
    """Собрать контекст движка из строк БД. Наружу — только dataclasses."""
    exercise = session_exercise.exercise
    from api.services.progression.metric_repository import build_metric_context
    metric_context = await build_metric_context(session, session_exercise, app_user_id, metric_history)
    history = (ExerciseHistory(exercise_id=exercise.id) if metric_context is not None else
               await load_history(session, app_user_id, exercise.id, load_context=load_context))
    step = (
        load_context.step_value * (0.45359237 if load_context.step_unit == "lb" else 1)
        if load_context is not None else step_kg(
            getattr(exercise, "equipment_needed", None) or [],
            (settings or {}).get("weight_unit", "kg"),
            (settings or {}).get("weight_steps"),
        )
    )

    rep_min = session_exercise.recommended_rep_min
    rep_max = session_exercise.recommended_rep_max
    if rep_min is None:
        rep_min, rep_max = params.TIER_REP_FALLBACK.get(
            getattr(exercise, "fatigue_tier", 2), params.TIER_REP_FALLBACK[2]
        )
        rep_range_source = params.REP_SOURCE_FALLBACK

    # P0-07: уровень готовности резолвится ЗДЕСЬ, а не в ядре движка.
    # Ядро не должно знать ни про JOINT_IMPACT, ни про мышцы — в
    # SchemeContext приходит готовый скаляр.
    exercise_readiness = level_for_exercise(readiness, build_exercise_target(exercise))

    return SchemeContext(
        history=history,
        state=rebuild_state(history, step),
        last_outcome=None,
        target_sets=session_exercise.target_sets or 3,
        rep_min=int(rep_min),
        rep_max=int(rep_max) if rep_max is not None else None,
        rep_range_source=rep_range_source,
        target_rir=(
            session_exercise.recommended_rir
            if session_exercise.recommended_rir is not None
            else params.DEFAULT_RIR
        ),
        equipment=tuple(getattr(exercise, "equipment_needed", None) or []),
        unit=(settings or {}).get("weight_unit", "kg"),
        weight_steps=(settings or {}).get("weight_steps") or {},
        experience_level=experience_level or "beginner",
        fatigue_tier=getattr(exercise, "fatigue_tier", 2),
        main_muscle_group=getattr(exercise, "main_muscle_group", None),
        phase_effort_tier=phase_effort_tier,
        days_since_last_session=_days_since(history),
        settings=settings or {},
        readiness_level=exercise_readiness.level,
        readiness_source=exercise_readiness.source,
        metric_context=metric_context,
        load_context=load_context,
        single_plate=(((getattr(session_exercise, "tracking_defaults", None) or {}).get("equipment") or {})
                      .get("inventory") or {}).get("plate_loading") == "single",
    )


def persist_prescription(
    session_exercise: WorkoutSessionExercise, prescription: Prescription
) -> None:
    """Сохранить предписание и его проекцию в плоские recommended_*.

    Write-once: непустое prescription не переписывается. Пользователь уже
    видел эту цель, и подменять её задним числом нельзя — иначе evaluate()
    сравнит факт с целью, которой человек не видел, и выставит недобор за
    невыполнение невидимого.
    """
    if session_exercise.prescription:
        return
    from api.services.progression.metric_types import MetricPrescription
    if isinstance(prescription, MetricPrescription):
        session_exercise.prescription = prescription.model_dump(mode='json')
        session_exercise.recommended_weight = None
        session_exercise.recommended_rep_min = None
        session_exercise.recommended_rep_max = None
        session_exercise.recommended_rir = prescription.target_rir
        session_exercise.target_sets = len(prescription.sets)
        return
    if not prescription.sets:
        return

    # P0-06, блокер 1: штампуем, для какого упражнения посчитано это
    # предписание. Единственная подпись принадлежности, которая переживёт
    # full_replace (exercise_id строки меняется, а write-once prescription —
    # нет); load_history сверяет эту метку при чтении истории (см. там же).
    basis = dict(prescription.basis)
    basis["exercise_id"] = session_exercise.exercise_id
    prescription = replace(prescription, basis=basis)

    session_exercise.prescription = prescription.to_dict()

    # Проекция первого рабочего подхода — единственное место, которое пишет
    # в плоские recommended_*. Их читают fatigue/, csv_format.py и старые
    # клиенты; другой код их трогать не должен, иначе они разъедутся с
    # prescription.
    first = prescription.sets[0]
    session_exercise.recommended_weight = first.weight_kg
    session_exercise.recommended_rep_min = first.rep_min
    session_exercise.recommended_rep_max = first.rep_max
    session_exercise.recommended_rir = first.rir

    # P0-07: число подходов — тоже проекция предписания, а не независимое
    # поле. apply_volume_trim режет Prescription.sets, а интерфейс показывает
    # плоское target_sets — без этой строки причина «сократили число
    # подходов» появлялась, а сама цифра не менялась.
    #
    # Накопления трима между тренировками не будет: строка
    # WorkoutSessionExercise создаётся заново на каждую сессию и target_sets
    # каждый раз заново приходит из плана.
    session_exercise.target_sets = len(prescription.sets)


async def _get_or_create_state(
    session: AsyncSession, app_user_id: int, exercise_id: int
) -> UserExerciseProgressionState:
    stmt = select(UserExerciseProgressionState).where(
        UserExerciseProgressionState.app_user_id == app_user_id,
        UserExerciseProgressionState.exercise_id == exercise_id,
    )
    row = (await session.execute(stmt)).scalars().first()
    if row is None:
        row = UserExerciseProgressionState(
            app_user_id=app_user_id, exercise_id=exercise_id
        )
        session.add(row)
    return row


def _apply_state(row: UserExerciseProgressionState, state: ProgressionState) -> None:
    row.working_e1rm = state.working_e1rm
    row.training_max = state.training_max
    row.best_e1rm_ever = state.best_e1rm_ever
    row.consecutive_misses = state.consecutive_misses
    row.sessions_since_gain = state.sessions_since_gain
    row.last_top_weight = state.last_top_weight
    row.last_scheme = state.last_scheme
    row.engine_version = ENGINE_VERSION


async def _load_settings(session: AsyncSession, app_user_id: int) -> dict[str, Any]:
    """Настройки пользователя (единица веса, шаги оборудования) из профиля.

    Профиля может не быть (например, у только что созданного пользователя) —
    тогда пустой dict, rounding.step_kg сам подставит DEFAULT_WEIGHT_STEPS.
    """
    settings = (
        await session.execute(
            select(AppUserProfile.settings).where(
                AppUserProfile.app_user_id == app_user_id
            )
        )
    ).scalar_one_or_none()
    return settings or {}


async def refresh_state(
    session: AsyncSession,
    app_user_id: int,
    exercise_id: int,
    next_prescription: Optional[Prescription],
) -> None:
    """Пересчитать кэш состояния из истории и положить предварительное предписание.

    Шаг округления считается ОТ РЕАЛЬНОГО ОБОРУДОВАНИЯ упражнения и настроек
    пользователя через rounding.step_kg — точно так же, как это делает
    build_context. Захардкоженный шаг 2.5 кг магический и неверен для
    гантелей, блочных тренажёров (шаг в фунтах) и пользовательских
    weight_steps. У refresh_state нет доступа к WorkoutSessionExercise (он
    вызывается и вне контекста конкретной сессии — например, после отдельного
    пересчёта), поэтому exercise и settings подгружаются здесь же по
    app_user_id/exercise_id — ценой одного доп. SELECT на упражнение и одного
    на профиль, что несравнимо дешевле неверного шага округления.
    """
    exercise = await session.get(Exercise, exercise_id)
    from api.services.progression.metric_types import MetricPrescription
    # Metric state is rebuilt from canonical facts on every request; never put it
    # in the legacy exercise-only state cache (which lacks physical/revision keys).
    if isinstance(next_prescription, MetricPrescription):
        row = (await session.execute(select(UserExerciseProgressionState).where(
            UserExerciseProgressionState.app_user_id == app_user_id,
            UserExerciseProgressionState.exercise_id == exercise_id))).scalars().first()
        if row is not None:
            row.next_prescription = None
        return
    settings = await _load_settings(session, app_user_id)
    step = step_kg(
        getattr(exercise, "equipment_needed", None) or [],
        settings.get("weight_unit", "kg"),
        settings.get("weight_steps"),
    )

    row = await _get_or_create_state(session, app_user_id, exercise_id)
    history = await load_history(session, app_user_id, exercise_id)
    _apply_state(row, rebuild_state(history, step))
    if next_prescription is not None:
        row.next_prescription = next_prescription.to_dict()


async def load_next_prescription(
    session: AsyncSession, app_user_id: int, exercise_id: int
) -> Optional[Prescription]:
    exercise = await session.get(Exercise, exercise_id)
    profile = getattr(exercise, 'tracking_profile', None)
    if profile and (profile.get('metric') != 'reps' or profile.get('load_family') != 'external'):
        return None  # Metric recommendations require a physical context and fresh source facts.
    stmt = select(UserExerciseProgressionState).where(
        UserExerciseProgressionState.app_user_id == app_user_id,
        UserExerciseProgressionState.exercise_id == exercise_id,
    )
    row = (await session.execute(stmt)).scalars().first()
    if row is None or not row.next_prescription:
        return None
    return Prescription.from_dict(row.next_prescription)


async def debug_all_states(
    session: AsyncSession, app_user_id: int
) -> list[UserExerciseProgressionState]:
    """Только для тестов: все строки состояния пользователя."""
    stmt = select(UserExerciseProgressionState).where(
        UserExerciseProgressionState.app_user_id == app_user_id
    )
    return list((await session.execute(stmt)).scalars().all())
