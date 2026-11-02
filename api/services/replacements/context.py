"""Read-only authorized replacement context. No prescription or history writes."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from types import SimpleNamespace
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from api.schemas.replacements import P116_RULES_VERSION
from api.services.models import Exercise, WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet, WorkoutPlan, WorkoutPlanExercise, UserObservation
from api.services.exercise_utils import get_base_exercise_query
from api.services.muscle_keys import to_system_key
from api.services.replacements.policy import normalize_working_fact, remaining_working_sets, history_policy, rank_candidates
from api.services.exercise_tracking.replacements import replacement_environment, replacement_eligibility

def revision(value):
    return sha256(json.dumps(value,sort_keys=True,default=str,separators=(',',':')).encode()).hexdigest()

def exercise_projection(exercise):
    main=to_system_key(exercise.main_muscle_group)
    secondary=[to_system_key(m) for m in exercise.secondary_muscle_groups or []]
    roles={m:'secondary' for m in secondary if m}
    if main: roles[main]='main'
    return dict(id=exercise.id,name=exercise.name,action=exercise.action,vector=exercise.vector,laterality=exercise.laterality,
                tracking_profile=exercise.tracking_profile,muscle_roles=roles if main and all(secondary) else None)

def candidate_catalog(exercise):
    return dict(**exercise_projection(exercise),
                source=exercise.source, exercise_source='user' if exercise.app_user_id is not None else 'global',
                main_muscle_group=exercise.main_muscle_group, secondary_muscle_groups=exercise.secondary_muscle_groups or [],
                equipment_needed=exercise.equipment_needed or [], fatigue_tier=exercise.fatigue_tier,
                category=exercise.category, difficulty=exercise.difficulty, description=exercise.description,
                catalog_key=exercise.catalog_key, localized_names=getattr(exercise,'localized_names',None),
                localized_descriptions=getattr(exercise,'localized_descriptions',None))

def matches_source(source,candidate):
    a,b=exercise_projection(source)['muscle_roles'],exercise_projection(candidate)['muscle_roles']
    sm,cm=to_system_key(source.main_muscle_group),to_system_key(candidate.main_muscle_group)
    if sm and sm==cm: return True
    return bool(a and b and source.action not in (None,'','unknown','not_applicable') and source.action==candidate.action
                and (sm in b or cm in a))

def pain_for_exercise(exercise,pain,*,known):
    from api.services.readiness.types import ExerciseTarget
    from api.services.readiness.verdict import _pain_hit
    if not known or exercise_projection(exercise)['muscle_roles'] is None: return 'unknown'
    target=ExerciseTarget(exercise.id,to_system_key(exercise.main_muscle_group),tuple(to_system_key(m) for m in exercise.secondary_muscle_groups or []),exercise.action or 'unknown')
    hits=[_pain_hit(place,target) for place,value in pain.items() if value>0]
    return 'limit' if 'main' in hits else 'caution' if 'secondary' in hits else 'ok'

def row_dict(row):
    return {c.key:getattr(row,c.key) for c in row.__table__.columns}

def slot_from_row(row,exercise):
    """Quota belongs to this row, never an inferred original replacement chain."""
    prescription=row.get('live_prescription') or row.get('prescription') or {}
    sets=prescription.get('sets') or []
    # Match the deployed execution view: a shown adapted prescription owns
    # today's slot count; raw target_sets still records the original structure.
    shown_sets=(row.get('prescription') or {}).get('sets') or []
    quota=row.get('target_sets') if row.get('replacement_context') else (len(shown_sets) if shown_sets else row.get('target_sets'))
    facts=[]
    parent_ids={s['id']:s.get('client_uuid') or f"server:{s['id']}" for s in row.get('sets',[]) if s.get('id') is not None}
    for s in row.get('sets',[]):
        if s.get('deleted'): continue
        raw={**s,'client_uuid':s.get('client_uuid') or f"server:{s.get('id')}",'parent_client_uuid':s.get('parent_client_uuid') or parent_ids.get(s.get('parent_set_id')),
             'anomalous':s.get('anomalous',s.get('is_anomalous',False))}
        facts.append(normalize_working_fact(raw))
    profile=exercise.tracking_profile or {}
    first=next((s for s in sets if s.get('kind')!='warmup'),{})
    range_value=prescription.get('range') or (row.get('tracking_defaults') or {}).get('range')
    if range_value is None:
        low=first.get('rep_min',row.get('recommended_rep_min'))
        high=first.get('rep_max',row.get('recommended_rep_max'))
        if low is not None: range_value={'rep_min':low,'rep_max':high}
    return dict(planned_sets=quota,remaining_sets=remaining_working_sets(quota,facts) if quota is not None else None,
        metric=profile.get('metric','reps'),range=range_value,target_rir=prescription.get('target_rir',first.get('rir',row.get('recommended_rir'))),
        inherited_scheme=prescription.get('scheme'),source_plan_exercise_id=row.get("source_plan_exercise_id"),
        **({'volume_adapted':True} if prescription.get('volume_delta',0)<0 or row.get('replacement_context') else {}))

async def _owned_exercise(db,owner_id,id):
    row=(await db.scalars(get_base_exercise_query(owner_id).where(Exercise.id==id))).first()
    if row is None: raise HTTPException(404,'Exercise not found')
    return row

async def _resolve_active(db,owner_id,request):
    snapshot=request.get('active_snapshot')
    if hasattr(snapshot,'model_dump'): snapshot=snapshot.model_dump(mode='json')
    uuid=request.get('workout_uuid') or (snapshot or {}).get('client_uuid')
    if not uuid: raise HTTPException(422,'workout_uuid required')
    workout=(await db.scalars(select(WorkoutSession).where(WorkoutSession.client_uuid==uuid,WorkoutSession.app_user_id==owner_id).options(selectinload(WorkoutSession.exercises).selectinload(WorkoutSessionExercise.sets)))).first()
    # Adopted own HTTP workouts acquire local UUIDs before their first sync.
    # A bounded owner-checked server alias is the existing sync snapshot protocol.
    if workout is None and snapshot and snapshot.get('server_id') is not None:
        if (await db.scalars(select(WorkoutSession.id).where(WorkoutSession.client_uuid==uuid))).first():
            raise HTTPException(404,'Workout not found')
        workout=(await db.scalars(select(WorkoutSession).where(WorkoutSession.id==snapshot['server_id'],WorkoutSession.app_user_id==owner_id).options(selectinload(WorkoutSession.exercises).selectinload(WorkoutSessionExercise.sets)))).first()
    if workout is None and not snapshot: raise HTTPException(404,'Workout not found')
    if workout and workout.status!='active': raise HTTPException(409,'Workout is not active')
    if snapshot:
        if snapshot.get('client_uuid')!=uuid or snapshot.get('status','active')!='active': raise HTTPException(422,'Invalid active snapshot')
        # Resolve every supplied server identity before reading client evidence.
        if snapshot.get('server_id') is not None and (not workout or snapshot['server_id']!=workout.id): raise HTTPException(404,'Workout not found')
        owned_rows={r.id:r for r in workout.exercises} if workout else {}
        owned_sets={s.id:(r,s) for r in owned_rows.values() for s in r.sets}
        plan_id=snapshot.get('plan_id')
        if plan_id is not None:
            plan=await db.get(WorkoutPlan,plan_id)
            if not plan or plan.app_user_id!=owner_id: raise HTTPException(404,'Plan not found')
        seen={}; seen_rows=set()
        for row in snapshot.get('exercises',[]):
            if row['client_uuid'] in seen_rows: raise HTTPException(422,'Duplicate exercise UUID')
            seen_rows.add(row['client_uuid'])
            await _owned_exercise(db,owner_id,row['exercise_id'])
            sid=row.get('server_id')
            if sid is not None and (sid not in owned_rows or owned_rows[sid].exercise_id!=row['exercise_id']): raise HTTPException(404,'Session exercise not found')
            for fact in row.get('sets',[]):
                fid=fact.get('server_id')
                if fid is not None and (fid not in owned_sets or owned_sets[fid][0].id!=sid): raise HTTPException(404,'Set not found')
                key=fact['client_uuid']
                identity=(row['client_uuid'],fact)
                if key in seen and seen[key]!=identity: raise HTTPException(422,'Contradictory set UUID')
                seen[key]=identity
        rows=[r for r in snapshot.get('exercises',[]) if not r.get('deleted') and r.get('client_uuid')==request.get('source_session_exercise_uuid')]
        # Environment is authoritative for persisted sessions. Unsynced sessions
        # may describe physical inventory, but never confer access to a gym.
        if workout is None:
            if (await db.scalars(select(WorkoutSession.id).where(WorkoutSession.client_uuid==uuid))).first(): raise HTTPException(404,'Workout not found')
            plan_id=snapshot.get('plan_id')
            if plan_id is not None:
                plan=await db.get(WorkoutPlan,plan_id)
                if not plan or plan.app_user_id!=owner_id: raise HTTPException(404,'Plan not found')
            workout=SimpleNamespace(id=None,client_uuid=uuid,gym_profile_id=snapshot.get('gym_profile_id'),gym_snapshot=snapshot.get('gym_snapshot'),band_availability_overrides=snapshot.get('band_availability_overrides'))
    else:
        rows=[{**row_dict(r),'sets':[row_dict(s) for s in r.sets]} for r in workout.exercises if r.client_uuid==request.get('source_session_exercise_uuid')]
    if len(rows)!=1 or rows[0]['exercise_id']!=request['source_exercise_id']: raise HTTPException(404,'Source session exercise not found')
    return workout,rows[0],snapshot

async def _collect(db,owner_id,request):
    from api.services.readiness import params
    from api.services.readiness.repository import checkin_enabled
    from api.services.exercise_search_service import ExerciseSearchService
    from api.services.progression.metric_repository import load_metric_history_batch
    from api.services.fatigue.service import load_replacement_fatigue_evidence
    now=datetime.now(timezone.utc)
    anchor=request.get('context_as_of')
    if anchor:
        anchor=datetime.fromisoformat(anchor.replace('Z','+00:00')) if isinstance(anchor,str) else anchor
        if anchor.tzinfo is None or not timedelta(0)<=now-anchor<=timedelta(minutes=5): raise HTTPException(422,'Context timestamp expired or in future')
    else: anchor=now
    source=await _owned_exercise(db,owner_id,request['source_exercise_id'])
    if request.get('candidate_exercise_id'): await _owned_exercise(db,owner_id,request['candidate_exercise_id'])
    workout=None; snapshot=None; completeness=[]
    if request['context_kind']=='active_session':
        workout,row,snapshot=await _resolve_active(db,owner_id,request)
        slot=slot_from_row(row,source)
    else:
        slot=request.get('draft_slot')
        if slot is None: raise HTTPException(422,'draft_slot required')
        slot=dict(slot)
        pid=slot.get('source_plan_exercise_id')
        if pid is not None:
            plan_row=(await db.scalars(select(WorkoutPlanExercise).join(WorkoutPlan).where(WorkoutPlanExercise.id==pid,WorkoutPlan.app_user_id==owner_id))).first()
            if plan_row is None or plan_row.exercise_id!=source.id: raise HTTPException(404,'Plan exercise not found')
    if slot['remaining_sets'] is None: completeness.append('slot_incomplete')
    environment=await replacement_environment(db,owner_id,workout,draft_gym_profile_id=request.get('draft_gym_profile_id') if request['context_kind']!='active_session' else None)
    profile,settings,gym,setups,bands=environment
    prefs=await ExerciseSearchService.preference_map(db,owner_id)
    catalog=list((await db.scalars(get_base_exercise_query(owner_id))).all())
    pool=[e for e in catalog if e.id!=source.id and matches_source(source,e) and prefs.get(e.id)!='disliked' and replacement_eligibility(e,settings,gym,setups,bands)[0]]
    evaluated_pool=list(pool)
    if request.get('selection_source')=='manual' and request.get('candidate_exercise_id') not in {e.id for e in pool}:
        explicit=await _owned_exercise(db,owner_id,request['candidate_exercise_id'])
        evaluated_pool.append(explicit)
    # Freshness and future bounds use wall time, independent of reusable anchor.
    observations=list((await db.scalars(select(UserObservation).where(UserObservation.app_user_id==owner_id,UserObservation.kind==params.KIND_PAIN,UserObservation.observed_at>=now-timedelta(days=params.PAIN_ACTIVE_DAYS),UserObservation.observed_at<=now).order_by(UserObservation.observed_at,UserObservation.id))).all()) if workout and checkin_enabled(settings) else []
    pain={r.subject:int(r.value) for r in observations if r.subject}
    from api.services.readiness.repository import verdict_for_checkin
    linked_uuid=request.get('readiness_checkin_uuid')
    linked=list((await db.scalars(select(UserObservation).where(UserObservation.app_user_id==owner_id,UserObservation.client_uuid==linked_uuid))).all()) if linked_uuid and checkin_enabled(settings) else []
    readiness=await verdict_for_checkin(db,owner_id,linked_uuid,settings)
    if checkin_enabled(settings) and readiness is None: completeness.append('readiness_incomplete')
    evidence=await load_replacement_fatigue_evidence(db,owner_id,now=now,active_workout_uuid=getattr(workout,'client_uuid',None),active_workout_id=getattr(workout,'id',None),active_snapshot=snapshot) if workout else None
    fatigued=[]
    if evidence:
        fatigued=evidence.pop('fatigued_muscles',[])
        completeness.extend(evidence['completeness'])
    else: completeness.append('fatigue_not_current')
    from api.services.exercise_tracking.replacements import replacement_history_ages
    history,histories,history_incomplete=await replacement_history_ages(db,owner_id,evaluated_pool,environment,now=now,as_of=anchor)
    completeness.extend(history_incomplete)
    if exercise_projection(source)['muscle_roles'] is None or any(exercise_projection(e)['muscle_roles'] is None for e in pool): completeness.append('muscle_profile_incomplete')
    context=dict(rules_version=P116_RULES_VERSION,owner_scope=f'account:{owner_id}',source_exercise_id=source.id,
        source_session_exercise_uuid=request.get('source_session_exercise_uuid'),context_kind=request['context_kind'],slot=slot,
        inventory_revision=revision([settings,row_dict(gym) if hasattr(gym,'__table__') else vars(gym),[row_dict(s) for s in setups],bands]),
        catalog_revision=revision([row_dict(e) for e in catalog]),observation_revision=revision([row_dict(r) for r in observations+linked]),
        history_revision=revision(histories),active_facts_revision=revision(snapshot or (row if workout else None)),as_of=anchor.isoformat(),completeness=sorted(set(completeness)),
        pain_by_exercise={str(e.id):pain_for_exercise(e,pain,known=bool(observations)) for e in evaluated_pool},fatigued_muscles=fatigued,
        history_by_exercise=history,history_window_days=history_policy()['history_window_days'],favorite_exercise_ids=sorted(k for k,v in prefs.items() if v=='favorite'))
    if workout:
        # Primitive server-produced assembly metadata, never a client authority.
        # Effective physical inventory is already covered by inventory_revision.
        context['assignment_environment']=json.loads(json.dumps({k:getattr(workout,k,None) for k in ('gym_profile_id','gym_snapshot','band_availability_overrides','app_user_mesocycle_id','mesocycle_phase','training_block_id')},default=str))
    if request['context_kind']!='active_session':
        context['assignment_environment']={'gym_profile_id':str(gym.id) if gym.id else None}
    if linked_uuid: context['readiness_checkin_uuid']=linked_uuid
    if readiness is not None: context['readiness']=readiness.to_dict()
    return context,source,pool,evidence

async def build_replacement_context(db,owner_id,request):
    return (await _collect(db,owner_id,request))[0]

async def contextual_alternatives(db,owner_id,request):
    context,source,pool,evidence=await _collect(db,owner_id,request)
    decisions=rank_candidates(exercise_projection(source),[exercise_projection(e) for e in pool],context)
    by_id={e.id:e for e in pool}
    candidates=[{**d,'exercise':candidate_catalog(by_id[d['exercise_id']])} for d in decisions]
    return dict(context=context,candidates=candidates,completeness=context['completeness'],fatigue_evidence=evidence)
