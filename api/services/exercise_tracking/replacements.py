"""Shared replacement ranking. Availability is decided before scoring."""
from dataclasses import dataclass
from api.services.gym_selection import _get

@dataclass(frozen=True)
class MatchScore:
    total: int
    matched_features: tuple[str, ...]


def replacement_score(source, candidate) -> MatchScore:
    def known_match(a,b):
        return a not in (None,'','unknown','not_applicable') and a == b
    matched=[]
    total=0
    for field,weight in (('action',40),('vector',20),('laterality',10)):
        if known_match(_get(source,field),_get(candidate,field)):
            total+=weight;matched.append(field)
    left,right=_get(source,'tracking_profile') or {},_get(candidate,'tracking_profile') or {}
    for field,weight in (('pattern_variant',4),('execution_kind',2),('metric',1)):
        if field=='pattern_variant' and 'action' not in matched:
            continue
        if known_match(_get(left,field),_get(right,field)):
            total+=weight;matched.append(field)
    return MatchScore(total,tuple(matched))


def replacement_sort_key(source,candidate):
    return (-replacement_score(source,candidate).total,_get(candidate,'name',''),_get(candidate,'id',0))


async def replacement_environment(db,owner_id,workout=None,*,draft_gym_profile_id=None):
    from sqlalchemy import select
    from types import SimpleNamespace
    from api.services.models import AppUserProfile, GymExerciseSetup, BandAvailabilityDefault
    from api.services.bands import owned_gym,list_band_sets,resolve_available_bands
    from api.services.equipment import CANONICAL
    from api.routers.plans import _allowed_equipment
    profile=(await db.scalars(select(AppUserProfile).where(AppUserProfile.app_user_id==owner_id))).first()
    settings=(profile.settings or {}) if profile else {}
    gym_id=getattr(workout,'gym_profile_id',None) if workout is not None else draft_gym_profile_id
    gym=await owned_gym(db,owner_id,gym_id) if gym_id else None
    gym_id=gym.id if gym else None
    setups=list((await db.scalars(select(GymExerciseSetup).where(GymExerciseSetup.gym_id==gym_id,GymExerciseSetup.deleted_at.is_(None),GymExerciseSetup.is_available.is_(True)))).all()) if gym_id else []
    defaults=(await db.scalars(select(BandAvailabilityDefault).where(BandAvailabilityDefault.app_user_id==owner_id,BandAvailabilityDefault.gym_id==gym_id))).all() if gym_id else []
    from uuid import UUID
    overrides={UUID(str(k)):v for k,v in (getattr(workout,'band_availability_overrides',None) or {}).items()}
    bands=resolve_available_bands(await list_band_sets(db,owner_id),gym_id,{r.set_id:r.default_bring for r in defaults},overrides)
    if gym is None:
        locations=settings.get('locations') or []
        allowed=_allowed_equipment(locations)
        if allowed is None:
            allowed=CANONICAL-{'sled','sled_harness','assisted_machine'}
        # A session inventory snapshot can further specify actual current stock.
        snapshot=getattr(workout,'gym_snapshot',None) or {}
        gym=SimpleNamespace(**{'id':None,'equipment':list(allowed),'implements':[],'equipment_counts':{},'discs':[],**{k:v for k,v in snapshot.items() if k in ('equipment','implements','equipment_counts','discs')}})
    return profile,settings,gym,setups,bands


def replacement_eligibility(exercise,settings,gym,setups,bands):
    from api.services.exercise_selection_engine import _forbidden_actions
    from api.services.gym_selection import eligible_for_gym
    if exercise.action in _forbidden_actions(settings.get('prehab_flags',[])):
        return False,None
    rows=[s for s in setups if s.exercise_id==exercise.id and s.exercise_source==('user' if exercise.app_user_id is not None else 'global')]
    decision=eligible_for_gym(exercise,gym,rows,('stack','plate_loaded'),bands)
    return decision.eligible,next((s for s in rows if s.id==decision.setup_id),None)


async def replacement_prescription(db,row,workout,owner_id,environment):
    """Fresh exercise identity: no retained targets, ranges, context or miss state."""
    from api.services.progression import repository as repo
    from api.services.progression.engine import plan_exercise
    from api.services.progression.resolve import override_for
    from api.services.exercise_tracking.current_equipment import assemble_current_tracking_defaults
    from api.services.calculate_exercise_recommendation import calculate_exercise_recommendations
    profile,settings,gym,setups,bands=environment
    _,setup=replacement_eligibility(row.exercise,settings,gym,setups,bands)
    for field in ('prescription','live_prescription','tracking_defaults','analytics_load_defaults','active_load_mode','active_setup_id','recommended_weight','recommended_rep_min','recommended_rep_max','recommended_rir','warmup_group'):
        setattr(row,field,None)
    if row.exercise.tracking_profile:
        row.tracking_defaults=await assemble_current_tracking_defaults(db, row.exercise,gym,bands,setup=setup)
    recs=await calculate_exercise_recommendations(db,owner_id,single_exercise_id=row.exercise_id,single_fatigue_tier=row.exercise.fatigue_tier or 2)
    rec=recs[0] if recs else {}
    for field in ('recommended_rir','recommended_rep_min','recommended_rep_max'):
        setattr(row,field,rec.get(field))
    phase=await repo.resolve_phase_effort_tier(db,workout.app_user_mesocycle_id,workout.mesocycle_phase,training_block_id=workout.training_block_id)
    ctx=await repo.build_context(db,row,owner_id,profile.experience_level if profile else None,settings,phase_effort_tier=phase)
    prescription=plan_exercise(ctx,override=override_for(settings,row.exercise_id))
    repo.persist_prescription(row,prescription)
    return prescription


async def replacement_history_ages(db,owner_id,candidates,environment,*,now,as_of):
    """Two history queries for the entire pool; physical compatibility is P1-11's.

    No current equipment preference query per candidate. Stock and available
    setups are already resolved by replacement_environment.
    """
    from sqlalchemy import select
    from api.services.models import WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet
    from api.services.progression.metric_repository import load_metric_history_batch
    from api.services.exercise_tracking.current_equipment import assemble_tracking_defaults
    from api.services.exercise_tracking.compatibility import recommendation_compatible
    from api.schemas.exercise_tracking import TrackingSetSnapshot, TrackingResult, TrackingLoad, EquipmentContext
    from api.services.exercise_tracking.legacy import legacy_scalar_eligible
    _,settings,gym,setups,bands=environment
    metric=[e for e in candidates if e.tracking_profile]
    history=await load_metric_history_batch(db,owner_id,[e.id for e in metric])
    result={}; incomplete=[]
    orders={(b.id,b.order_revision):tuple(x.id for x in sorted(b.bands,key=lambda x:x.position)) for b in bands}
    for e in metric:
        _,setup=replacement_eligibility(e,settings,gym,setups,bands)
        defaults=assemble_tracking_defaults(e,gym,bands,setup=setup)
        equipment=defaults['equipment']; loads=equipment['loads']
        if not loads:
            incomplete.append('history_compatibility_required');continue
        probes=[TrackingSetSnapshot(schema_version=1,profile=e.tracking_profile,equipment_context=EquipmentContext.model_validate(equipment['context']),
            result=TrackingResult(state='pending',load=TrackingLoad.model_validate(load))) for load in loads]
        eligible=[f.at for f in history.get(e.id,()) if f.at<=now and not f.anomalous and f.snapshot.result.state=='performed'
            and any(recommendation_compatible(f.snapshot,p,orders) for p in probes)]
        result[str(e.id)]=round(max(0,(as_of-max(eligible)).total_seconds()/86400),6) if eligible else None
    legacy=[e for e in candidates if not e.tracking_profile]
    rows=(await db.execute(select(WorkoutSessionExercise.exercise_id,WorkoutSession.finished_at,WorkoutSessionSet).join(
        WorkoutSessionSet,WorkoutSessionSet.workout_session_exercise_id==WorkoutSessionExercise.id).join(
        WorkoutSession,WorkoutSessionExercise.workout_session_id==WorkoutSession.id).where(
        WorkoutSession.app_user_id==owner_id,WorkoutSession.status=='finished',WorkoutSession.finished_at<=now,
        WorkoutSessionExercise.exercise_id.in_([e.id for e in legacy]),WorkoutSessionSet.is_completed.is_(True),
        WorkoutSessionSet.is_anomalous.is_(False),WorkoutSessionSet.set_type=='normal',WorkoutSessionSet.parent_set_id.is_(None)))).all() if legacy else []
    by_id={e.id:[] for e in legacy}
    for id,at,fact in rows:
        # Machine context requires a known basis; never reuse generic history.
        if fact.load_mode in ('stack','plate_loaded') or not legacy_scalar_eligible(fact.performance_snapshot): continue
        if fact.weight is not None and fact.reps and fact.reps>0: by_id[id].append(at)
    result.update({str(id):round(max(0,(as_of-max(dates)).total_seconds()/86400),6) if dates else None for id,dates in by_id.items()})
    return result,{'metric':history,'legacy':[(id,at,row.id,row.performance_revision,row.updated_at) for id,at,row in rows]},incomplete
