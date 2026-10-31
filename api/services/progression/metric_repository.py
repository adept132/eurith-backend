"""Full-history metric replay. No mutable miss cache or history-window truncation."""
from datetime import timezone
from sqlalchemy import select
from pydantic import ValidationError
from api.schemas.exercise_tracking import TrackingSetSnapshot
from api.services.models import WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet
from api.services.progression.metric_types import MetricPositionFact
from api.services.exercise_tracking.compatibility import recommendation_key


async def build_metric_context(db, exercise, owner_id, history_batch=None):
    from api.schemas.exercise_tracking import TrackingProfile, TrackingRange, EquipmentContext, TrackingTarget, TrackingLoad
    from api.services.progression.metric_types import MetricContext, MetricEquipment, BandOrder
    from api.services.progression.dispatch import uses_metric_progression
    raw = getattr(exercise.exercise, 'tracking_profile', None)
    if not raw:
        return None
    profile = TrackingProfile.model_validate(raw)
    if not uses_metric_progression(profile):
        return None
    from api.schemas.tracking_configuration import validate_configuration
    from fastapi import HTTPException
    try:
        defaults = validate_configuration(exercise.tracking_defaults or {})
    except ValueError as exc:
        raise HTTPException(422, 'Invalid tracking configuration') from exc
    # A missing physical setup is explicitly unknown, not a key shared with
    # real equipment. Structure/range defaults never become personal targets.
    equipment = MetricEquipment.model_validate(defaults['equipment']) if defaults.get('equipment') else MetricEquipment(
        context=EquipmentContext(physical_key=f'unknown:{owner_id}:{exercise.exercise_id}'))
    default_range = ({'minimum': 20, 'maximum': 40, 'increment': 5} if profile.metric == 'steps' else
        {'minimum': 20, 'maximum': None if profile.allowed_modes == ('bodyweight',) else 60, 'increment': 5} if profile.metric == 'seconds' else
        {'minimum': 6, 'maximum': 12, 'increment': 1})
    ordinals = tuple(range(1, (exercise.target_sets or 3) + 1))
    facts = (history_batch if history_batch is not None else await load_metric_history_batch(db, owner_id, [exercise.exercise_id])).get(exercise.exercise_id, ())
    retained = {int(k): TrackingTarget.model_validate(v) for k, v in defaults.get('retained_targets', {}).items()}
    manual = {int(k): TrackingTarget.model_validate(v) for k, v in defaults.get('manual_targets', {}).items()}
    # Saved client JSON is not authority for owner, physical setup or band order.
    from api.services.bands import owned_gym, validate_band_snapshot
    from api.services.models import GymExerciseSetup, BandSetOrderVersion, BandSet, Band
    from fastapi import HTTPException
    context = equipment.context
    from api.services.bands import list_band_sets, resolve_available_bands
    from api.services.models import BandAvailabilityDefault
    from uuid import UUID
    defaults_rows = (await db.scalars(select(BandAvailabilityDefault).where(
        BandAvailabilityDefault.app_user_id == owner_id,
        BandAvailabilityDefault.gym_id == context.gym_profile_id))).all() if context.gym_profile_id else []
    session_id = getattr(exercise, 'workout_session_id', None)
    current_session = await db.get(WorkoutSession, session_id) if session_id else None
    overrides = {UUID(str(key)):value for key,value in (current_session.band_availability_overrides or {}).items()} if current_session is not None and current_session.app_user_id == owner_id else {}
    bands = (resolve_available_bands(await list_band_sets(db, owner_id), context.gym_profile_id,
        {row.set_id:row.default_bring for row in defaults_rows}, overrides)
        if any(mode in ('band_assistance','band_resistance') for mode in profile.allowed_modes) else ())
    if context.gym_profile_id is None and any(mode in ('band_assistance','band_resistance') for mode in profile.allowed_modes):
        from api.services.exercise_tracking.current_equipment import assemble_current_tracking_defaults
        current = await assemble_current_tracking_defaults(db, exercise.exercise, None, bands)
        band_loads = [load for load in current['equipment']['loads'] if load.get('band')]
        equipment = equipment.model_copy(update={'loads': tuple(load for load in equipment.loads if load.band is None) +
            tuple(TrackingLoad.model_validate(load) for load in band_loads)})
    # Refresh only the new session context; the confirmed template remains immutable.
    # Current stock and availability are authoritative over a saved generator snapshot.
    if context.gym_profile_id is not None:
        from api.services.exercise_tracking.current_equipment import assemble_current_tracking_defaults
        from api.services.bands import list_band_sets, resolve_available_bands
        from api.services.models import BandAvailabilityDefault
        gym = await owned_gym(db, owner_id, context.gym_profile_id)
        setup = await db.get(GymExerciseSetup, context.setup_id) if context.setup_id else None
        if setup is not None and (setup.gym_id != gym.id or setup.exercise_id != exercise.exercise_id or
                setup.exercise_source != ('user' if exercise.exercise.app_user_id is not None else 'global') or
                setup.deleted_at is not None or not setup.is_available):
            raise HTTPException(404, 'Setup not found')
        previous = dict(defaults)
        manual_targets = previous.pop('manual_targets', {})
        fresh = await assemble_current_tracking_defaults(db, exercise.exercise, gym, bands, previous, setup)
        defaults = {**fresh, 'manual_targets': manual_targets}
        equipment = MetricEquipment.model_validate(fresh['equipment'])
        context = equipment.context
    if context.gym_profile_id is not None:
        await owned_gym(db, owner_id, context.gym_profile_id)
    if context.setup_id is not None:
        setup = await db.get(GymExerciseSetup, context.setup_id)
        if (setup is None or setup.gym_id != context.gym_profile_id or setup.exercise_id != exercise.exercise_id
                or setup.deleted_at is not None or not setup.is_available):
            raise HTTPException(404, 'Setup not found')
    loads = list(equipment.loads)
    for load in loads + [t.load for t in (*retained.values(), *manual.values())]:
        if load.band:
            await validate_band_snapshot(db, owner_id, load.band)
    band_ids = {load.band.band_id for load in loads if load.band}
    orders = ()
    if band_ids:
        active = set((await db.scalars(select(Band.id).join(BandSet, Band.set_id == BandSet.id).where(
            Band.id.in_(band_ids), BandSet.app_user_id == owner_id,
            Band.deleted_at.is_(None), BandSet.deleted_at.is_(None)))).all())
        loads = [load for load in loads if not load.band or load.band.band_id in active]
        equipment = equipment.model_copy(update={'loads': tuple(loads)})
        versions = (await db.scalars(select(BandSetOrderVersion).join(BandSet,
            BandSetOrderVersion.set_id == BandSet.id).where(BandSet.app_user_id == owner_id))).all()
        orders = tuple(BandOrder(set_id=o.set_id, revision=o.order_revision, band_ids=o.band_ids) for o in versions)
    from api.schemas.exercise_tracking import TrackingResult
    from api.services.exercise_tracking.compatibility import recommendation_compatible
    order_map = {(o.set_id, o.revision): o.band_ids for o in orders}
    # A persistent template target seeds the first assignment only. Later starts
    # continue eligible historical assignments; explicit current manual choices
    # keep their separate priority and begin a fresh miss chain.
    for ordinal, target in list(retained.items()):
        probe = TrackingSetSnapshot(schema_version=1, profile=profile, equipment_context=context,
            target=target, result=TrackingResult(state='pending'))
        if any(f.working_ordinal == ordinal and not f.anomalous and f.snapshot.target is not None
               and recommendation_compatible(f.snapshot, probe, order_map)
               and (f.snapshot.target.load.band is None or any(
                   load.band and load.band.band_id == f.snapshot.target.load.band.band_id
                   and load.band.set_id == f.snapshot.target.load.band.set_id for load in loads))
               for f in facts):
            retained.pop(ordinal)
    retained.update(manual)
    return MetricContext(profile=profile, range=TrackingRange.model_validate(defaults.get('range') or default_range),
        equipment=equipment, history=facts, target_rir=min(4, exercise.recommended_rir if exercise.recommended_rir is not None else 2),
        working_ordinals=ordinals, retained_targets=retained,
        orders=orders)


async def load_metric_history_batch(db, owner_id, exercise_refs):
    """One query for every requested exercise, including skipped/pending positions."""
    if not exercise_refs:
        return {}
    rows = (await db.execute(select(WorkoutSessionSet, WorkoutSessionExercise.exercise_id,
        WorkoutSessionExercise.id, WorkoutSession.finished_at).join(WorkoutSessionExercise,
        WorkoutSessionSet.workout_session_exercise_id == WorkoutSessionExercise.id).join(
        WorkoutSession, WorkoutSessionExercise.workout_session_id == WorkoutSession.id).where(
        WorkoutSession.app_user_id == owner_id, WorkoutSession.status == 'finished',
        # Foreign setup/band identities are descriptive provenance. They need
        # explicit local verification before establishing recommendation basis.
        WorkoutSession.import_source.is_(None),
        WorkoutSessionExercise.exercise_id.in_(exercise_refs)).order_by(
        WorkoutSession.finished_at, WorkoutSession.id, WorkoutSessionExercise.id,
        WorkoutSessionSet.set_number, WorkoutSessionSet.id))).all()
    result = {ref: [] for ref in exercise_refs}
    ordinals = {}
    seen = set()
    for row, ref, exercise_instance, at in rows:
        if row.id in seen:
            continue
        seen.add(row.id)
        if (row.set_type or 'normal') != 'normal' or row.parent_set_id is not None:
            continue
        ordinal = ordinals.get(exercise_instance, 0) + 1
        ordinals[exercise_instance] = ordinal
        if not row.performance_snapshot or at is None:
            continue
        try:
            snapshot = TrackingSetSnapshot.model_validate(row.performance_snapshot)
        except ValidationError:
            continue
        result[ref].append(MetricPositionFact(working_ordinal=ordinal, snapshot=snapshot,
            at=at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at,
            anomalous=bool(row.is_anomalous)))
    return {ref: tuple(facts) for ref, facts in result.items()}


async def load_metric_history(db, owner_id, exercise_ref, context_key, working_ordinals):
    facts = (await load_metric_history_batch(db, owner_id, [exercise_ref])).get(exercise_ref, ())
    # Coarse grouping only. The engine MUST additionally apply recommendation_compatible
    # using the currently confirmed loads and complete band orders.
    return tuple(f for f in facts if f.working_ordinal in working_ordinals
                 and recommendation_key(f.snapshot) == context_key)
