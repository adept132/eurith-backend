from uuid import uuid4
import pytest
import json
from copy import deepcopy
from pathlib import Path
from tests.integration.test_replacement_sync import candidate

@pytest.mark.asyncio
async def test_readiness_preview_own_history_fixed_quota_applies(client,db,test_user,fresh_exercise,candidate):
    from datetime import datetime,timezone
    from api.services.models import WorkoutSession,WorkoutSessionExercise,WorkoutSessionSet,UserObservation
    from tests.integration.test_machine_mode_sync import snapshot
    now=datetime.now(timezone.utc)
    past=WorkoutSession(app_user_id=test_user.id,source='free',status='finished',started_at=now,finished_at=now);db.add(past);await db.flush()
    ex=WorkoutSessionExercise(workout_session_id=past.id,exercise_id=candidate.id,order_index=0);db.add(ex);await db.flush()
    ex.prescription=dict(scheme='double',reason_code='manual',sets=[dict(set_number=1,weight_kg=40,rep_min=6,rep_max=8,rir=0,kind='normal')],basis={'exercise_id':candidate.id,'rep_range':[6,8]})
    db.add(WorkoutSessionSet(workout_session_exercise_id=ex.id,set_number=1,set_type='normal',weight=40,reps=8,is_completed=True))
    linked=str(uuid4())
    for kind,value in [('sleep',1),('stress',5)]:db.add(UserObservation(app_user_id=test_user.id,client_uuid=linked,kind=kind,value=value,source='checkin',observed_at=now))
    await db.commit()
    body=snapshot(fresh_exercise.id);body['exercises'][0].update(target_sets=4,recommended_rep_min=6,recommended_rep_max=8,recommended_rir=0)
    saved=await client.post('/sync/workouts',json=body);assert saved.status_code==200,saved.text
    req=dict(context_kind='active_session',source_exercise_id=fresh_exercise.id,candidate_exercise_id=candidate.id,workout_uuid=body['client_uuid'],source_session_exercise_uuid='exercise-1',readiness_checkin_uuid=linked,selection_source='manual')
    response=await client.post('/exercises/replacements/preview',json=req);assert response.status_code==200,response.text
    p=response.json();a=p['assignment'];assert a['basis']=='own_history' and a['target_sets']==len(a['prescription']['sets'])==4
    assert all(s['weight_kg']<=40 for s in a['prescription']['sets'])
    op=dict(operation_id=str(uuid4()),source_session_exercise_uuid='exercise-1',target_exercise_id=candidate.id,assignment_revision=1,expected_workout_version=saved.json()['sync_version'],context_fingerprint=p['context_fingerprint'],original_target_sets=4,source_plan_exercise_id=None,inherited_scheme=a['scheme'])
    request={**req,'context_as_of':p['context']['as_of'],'context':p['context'],'operation':op,'assignment':a,'local_revision':'fixed-quota'}
    workout=saved.json()['workout'];url=f"/exercises/sessions/{workout['id']}/exercises/{workout['exercises'][0]['id']}/replace"
    applied=await client.post(url,json={'new_exercise_id':candidate.id,'contextual':request});assert applied.status_code==200,applied.text
    assert applied.json()['remaining_sets']==4

@pytest.mark.asyncio
async def test_server_candidate_producer(client,db,test_user,fresh_exercise):
    from api.services.models import Exercise,UserExercisePreference
    source=fresh_exercise;source.main_muscle_group='Chest';source.fatigue_tier=1
    target=Exercise(app_user_id=test_user.id,source='custom',name='Final manual '+uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Back',fatigue_tier=3,equipment_needed=[],description='Candidate description')
    db.add(target);await db.flush()
    db.add(UserExercisePreference(app_user_id=test_user.id,exercise_id=target.id,exercise_name=target.name,preference='disliked'));await db.commit()
    request=dict(source_exercise_id=source.id,candidate_exercise_id=target.id,context_kind='plan_draft',selection_source='manual',draft_slot=dict(planned_sets=4,remaining_sets=4,metric='reps',range=dict(rep_min=6,rep_max=None),target_rir=0,inherited_scheme='double'))
    response=await client.post('/exercises/replacements/preview',json=request);assert response.status_code==200,response.text
    data=response.json();exercise=data['candidate']['exercise']
    from sqlalchemy import delete
    await db.execute(delete(UserExercisePreference).where(UserExercisePreference.exercise_id==target.id));await db.commit()
    assert exercise['main_muscle_group']=='Back' and exercise['fatigue_tier']==3
    assert exercise['description']=='Candidate description' and exercise['exercise_source']=='user'
    assert 'localized_names' in exercise and 'localized_descriptions' in exercise
    target.main_muscle_group='Chest';await db.commit()
    automatic=await client.post('/exercises/replacements/alternatives',json={**request,'candidate_exercise_id':None,'selection_source':'recommended'})
    # Disliked is correctly excluded; metadata is complete when the same candidate becomes eligible.
    from sqlalchemy import delete
    await db.execute(delete(UserExercisePreference).where(UserExercisePreference.exercise_id==target.id));await db.commit()
    automatic=await client.post('/exercises/replacements/alternatives',json={**request,'candidate_exercise_id':None,'selection_source':'recommended'})
    assert automatic.status_code==200,automatic.text
    row=next(c for c in automatic.json()['candidates'] if c['exercise_id']==target.id)
    assert row['exercise']['fatigue_tier']==3 and row['exercise']['description']=='Candidate description'
    import os
    if os.environ.get('P116_PREVIEW_EXPORT'):
        Path(os.environ['P116_PREVIEW_EXPORT']).write_text(json.dumps(data),encoding='utf8')

@pytest.mark.asyncio
@pytest.mark.parametrize('scenario',['plan-empty','plan-split','chain','skipped','manual-warmup','skip-intent'])
async def test_actual_hook_snapshot_through_asgi(client,db,test_user,fresh_exercise,candidate,scenario,monkeypatch):
    from api.services.models import Exercise,WorkoutPlan,WorkoutPlanExercise
    from api.services.replacements.policy import context_fingerprint
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1','true')
    body=json.loads((Path(__file__).parents[1]/f'fixtures/{scenario}.json').read_text())
    for record in body['replacement_operations']:
        assert context_fingerprint(record['context'])==record['operation']['context_fingerprint']==record['assignment']['context_fingerprint']
    third=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Chest',equipment_needed=[])
    db.add(third);await db.flush()
    ids={1:fresh_exercise.id,2:candidate.id,3:third.id}
    slot_id=None
    if scenario.startswith('plan'):
        plan=WorkoutPlan(app_user_id=test_user.id,name='Hook plan',day_tag='push',micro_tag='adaptive',meso_tag='adaptive');db.add(plan);await db.flush()
        slot=WorkoutPlanExercise(plan_id=plan.id,exercise_id=fresh_exercise.id,order_index=0,target_sets=4);db.add(slot);await db.flush();slot_id=slot.id;body['plan_id']=plan.id
    await db.commit()
    operations={}
    def row_identity(row):
        row['exercise_id']=ids[row['exercise_id']]
        if row.get('source_plan_exercise_id') is not None:row['source_plan_exercise_id']=slot_id
        if row.get('replacement_context'):row['replacement_context']=deepcopy(operations[row['replacement_context']['operation_id']])
        for field in ('prescription','live_prescription'):
            if row.get(field) and row[field].get('basis',{}).get('exercise_id') in ids:row[field]['basis']['exercise_id']=ids[row[field]['basis']['exercise_id']]
    for record in body['replacement_operations']:
        row_identity(record['source'])
        ctx=record['context'];ctx['owner_scope']=f'local:{test_user.firebase_uid}';ctx['source_exercise_id']=ids[ctx['source_exercise_id']];ctx['slot']['source_plan_exercise_id']=slot_id
        record['operation']['target_exercise_id']=ids[record['operation']['target_exercise_id']];record['operation']['source_plan_exercise_id']=slot_id
        a=record['assignment'];a['exercise_id']=ids[a['exercise_id']];a['prescription']['basis']['exercise_id']=a['exercise_id']
        fp=context_fingerprint(ctx);a['context_fingerprint']=fp;record['operation']['context_fingerprint']=fp
        record['request_payload']=json.dumps({k:record[k] for k in ('operation','assignment','context','local_revision','selection_source')})
        operations[record['operation']['operation_id']]=record['operation']
    for row in body['exercises']:row_identity(row)
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==200,response.text
    assert [r['original_target_sets'] for r in operations.values()]==[4]*len(operations)
    body['base_version']=response.json()['sync_version']
    assert (await client.post('/sync/workouts',json=body)).status_code==200

@pytest.mark.asyncio
async def test_skip_omission_preserves_and_explicit_resume_clears(client,fresh_exercise):
    from tests.integration.test_machine_mode_sync import snapshot
    body=snapshot(fresh_exercise.id);body['exercises'][0]['skip_remaining']=True
    response=await client.post('/sync/workouts',json=body);assert response.status_code==200,response.text
    assert response.json()['workout']['exercises'][0]['skip_remaining'] is True
    body['base_version']=response.json()['sync_version'];del body['exercises'][0]['skip_remaining']
    response=await client.post('/sync/workouts',json=body);assert response.status_code==200,response.text
    assert response.json()['workout']['exercises'][0]['skip_remaining'] is True
    body['base_version']=response.json()['sync_version'];body['exercises'][0]['skip_remaining']=False
    response=await client.post('/sync/workouts',json=body);assert response.json()['workout']['exercises'][0]['skip_remaining'] is False

@pytest.mark.asyncio
async def test_actual_draft_wire_create_update_owned_physical_and_start(client,db,test_user,fresh_exercise,candidate):
    from tests.integration.test_machine_mode_sync import configured
    from api.services.models import WorkoutPlanExercise
    from sqlalchemy import select
    payload=json.loads((Path(__file__).parents[1]/'fixtures/final_draft_save.json').read_text())
    payload['exercises'][0]['exercise_id']=candidate.id
    gym,setup,_=await configured(db,test_user.id,fresh_exercise.id)
    physical=dict(exercise_id=fresh_exercise.id,order_index=2,target_sets=2,fatigue_tier=2,primary_muscle='Chest',override_reps='8-10',load_mode='stack',setup_id=str(setup.id),load_snapshot={'gym_id':str(gym.id),'setup_id':str(setup.id),'mode':'stack','step_value':5})
    payload['exercises'].append(physical)
    response=await client.post('/plans/',json=payload);assert response.status_code==201,response.text
    plan_id=response.json()['plan_id']
    response=await client.put(f'/plans/{plan_id}',json=payload);assert response.status_code==200,response.text
    slots=list((await db.scalars(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==plan_id).order_by(WorkoutPlanExercise.order_index))).all())
    assert slots[0].override_reps=='6+' and slots[0].override_rir==0 and slots[0].progression_scheme=='double'
    assert str(slots[1].setup_id)==physical['setup_id'] and slots[1].load_snapshot==physical['load_snapshot']
    absent=deepcopy(payload)
    absent['exercises'][1]['plan_exercise_id']=slots[1].id
    for key in ('load_mode','setup_id','load_snapshot'):absent['exercises'][1].pop(key)
    await db.commit()
    response=await client.put(f'/plans/{plan_id}',json=absent);assert response.status_code==200,response.text
    assert (await client.put(f'/plans/{plan_id}',json=absent)).status_code==200
    retained=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==plan_id,WorkoutPlanExercise.exercise_id==fresh_exercise.id).execution_options(populate_existing=True))
    assert retained.id==absent['exercises'][1]['plan_exercise_id']
    assert retained.setup_id==setup.id and retained.load_snapshot==physical['load_snapshot']
    clear=deepcopy(absent);clear['exercises'][1].update(plan_exercise_id=retained.id,load_mode=None,setup_id=None,load_snapshot=None)
    await db.commit()
    response=await client.put(f'/plans/{plan_id}',json=clear);assert response.status_code==200,response.text
    assert (await client.put(f'/plans/{plan_id}',json=clear)).status_code==200
    cleared=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==plan_id,WorkoutPlanExercise.exercise_id==fresh_exercise.id).execution_options(populate_existing=True))
    assert cleared.id==clear['exercises'][1]['plan_exercise_id']
    assert cleared.setup_id is None and cleared.load_mode is None and cleared.load_snapshot is None
    forged=deepcopy(payload);forged['exercises'][0].update(load_mode='stack',setup_id=str(setup.id))
    assert (await client.put(f'/plans/{plan_id}',json=forged)).status_code==404
    await db.commit()
    started=await client.post('/workouts/start',json={'source':'free','plan_id':plan_id});assert started.status_code==200,started.text
    detail=(await client.get(f"/workouts/{started.json()['id']}")).json()
    first=detail['exercises'][0]
    assert first['recommended_rep_min']==6 and first['recommended_rep_max'] is None and first['recommended_rir']==0
    assert first['prescription']['scheme']=='double'
    assert all(s['weight_kg'] is None and s['rep_max'] is None for s in first['prescription']['sets'])

@pytest.mark.asyncio
@pytest.mark.parametrize('typed',[False,True])
async def test_actual_generator_preview_confirm_configuration(client,db,test_user,fresh_exercise,monkeypatch,typed):
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    from datetime import date
    from api.routers import plans
    from api.schemas.plan import GenerationComparison
    from api.services.models import WorkoutPlanExercise
    from sqlalchemy import select
    if typed:
        fresh_exercise.tracking_profile=dict(schema_version=1,metric='seconds',load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='none',execution_kind='static',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    await db.commit()
    profile=NS(experience_level='intermediate',settings={},volume_budget={})
    blueprint=NS(id=uuid4(),name='Split',length_days=1,slots=[NS(day_order=1,day=NS(name='Push',template_type='push',muscle_targets=[1]))])
    monkeypatch.setattr(plans,'_load_generation_context',AsyncMock(return_value=(profile,blueprint,[fresh_exercise],None)))
    monkeypatch.setattr(plans.VolumeService,'calculate_session_targets',AsyncMock(return_value={'chest':{'target_sets':4}}))
    monkeypatch.setattr(plans,'_generation_comparison',AsyncMock(return_value=GenerationComparison(applied_from=date.today(),mode='full')))
    row=dict(exercise_id=fresh_exercise.id,name=fresh_exercise.name,target_sets=4,order_index=1,fatigue_tier=3,primary_muscle='Chest',tracking_exercise_id=fresh_exercise.id,tracking_metric='seconds' if typed else 'reps',tracking_prescription={'range':{'minimum':20,'maximum':None,'increment':5}} if typed else None,override_reps=None if typed else '6+',override_rir=0,progression_scheme=None if typed else 'fixed_increment',selection_origin='manual')
    day=dict(day_tag='push',day_name='Push',exercises=[row],coverage={},warnings=[])
    request=dict(days=[day],config={'allowed_tracking_metrics':['seconds'] if typed else ['reps']})
    preview=await client.post('/plans/generate/preview',json=request);assert preview.status_code==200,preview.text
    request['days']=preview.json()['days']
    confirmed=await client.post('/plans/generate/confirm',json=request);assert confirmed.status_code==200,confirmed.text
    plan_id=confirmed.json()['created_plan_ids'][0]
    slot=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==plan_id))
    assert slot.progression_scheme==row['progression_scheme'] and slot.override_rir==0
    if typed:assert slot.tracking_prescription['range']==row['tracking_prescription']['range']
    else:assert slot.override_reps=='6+'
    await db.commit()
    started=await client.post('/workouts/start',json={'source':'free','plan_id':plan_id});assert started.status_code==200,started.text
    detail=(await client.get(f"/workouts/{started.json()['id']}")).json()['exercises'][0]
    if typed:assert detail['prescription']['range']==row['tracking_prescription']['range']
    else:assert detail['prescription']['scheme']=='fixed_increment' and detail['recommended_rep_max'] is None
@pytest.mark.asyncio
async def test_locked_future_plan_rejects_duplicate_absent_from_current_session(client,db,test_user):
    from tests.integration.test_plan_replacement_api import _seed_preview
    from api.services.models import WorkoutPlanExercise,WorkoutPlan
    from sqlalchemy import select,func
    plan,routine,*_=await _seed_preview(db,test_user.id)
    slot=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==plan.id))
    target=routine.exercises[0].exercise_id
    db.add(WorkoutPlanExercise(plan_id=plan.id,exercise_id=target,order_index=1,target_sets=2));await db.commit()
    count=await db.scalar(select(func.count()).select_from(WorkoutPlan))
    response=await client.post('/exercises/replacements/plan-slot',json=dict(plan_id=plan.id,source_plan_exercise_id=slot.id,candidate_id=target,full_slot={'target_sets':slot.target_sets},expected_revision=plan.revision,operation_id=str(uuid4())))
    assert response.status_code==409
    assert await db.scalar(select(func.count()).select_from(WorkoutPlan))==count
