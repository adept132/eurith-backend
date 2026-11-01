import pytest


@pytest.mark.asyncio
async def test_workout_nested_exercise_preserves_canonical_tracking_profile(client, fresh_exercise, db, monkeypatch):
    """The shared row must receive its metric from real workout responses, including reloads."""
    from uuid import uuid4
    from api.schemas.exercise_tracking import TrackingProfile
    profile = dict(schema_version=1, metric='seconds', load_family='bodyweight', allowed_modes=['bodyweight'],
        weight_basis='none', execution_kind='static', regional_profile=dict(known=False, regions={}, source='test', revision=1), source='test', revision=1)
    fresh_exercise.tracking_profile = profile
    fresh_exercise.catalog_key = 'qa-hold-' + uuid4().hex
    await db.commit()
    monkeypatch.setenv('P111_TRACKING_ENABLED', '1')
    target = dict(assignment_id=str(uuid4()), metric='seconds', value=30, load={'mode': 'bodyweight'}, target_rir=2)
    config = {'range': {'minimum': 20, 'maximum': 60, 'increment': 5},
        'equipment': {'context': {'physical_key': 'hold:floor'}, 'loads': [{'mode': 'bodyweight'}]},
        'retained_targets': {'1': target}}
    routine = await client.post('/workout-routines', json={'name': 'Profile roundtrip', 'exercises': [
        {'exercise_id': fresh_exercise.id, 'order_index': 0, 'target_sets': 1, 'set_kinds': ['normal'], 'tracking_prescription': config}]})
    assert routine.status_code == 201, routine.text
    started = await client.post(f"/workout-routines/{routine.json()['id']}/start")
    assert started.status_code == 201, started.text
    workout_id = started.json()['id']
    expected = TrackingProfile.model_validate(profile).model_dump(mode='json')
    responses = [routine.json(), started.json()]
    for gate in ('1', '0'):
        monkeypatch.setenv('P111_TRACKING_ENABLED', gate)
        capabilities = await client.get('/exercises/tracking-capabilities')
        assert capabilities.status_code == 200
        assert capabilities.json()['write_enabled'] is (gate == '1')
        for path in (f'/workouts/{workout_id}', '/workouts/active'):
            response = await client.get(path)
            assert response.status_code == 200, response.text
            responses.append(response.json())
    for response in responses:
        exercise = response['exercises'][0]['exercise']
        assert exercise.get('tracking_profile') == expected
        assert exercise.get('catalog_key') == fresh_exercise.catalog_key
    assert started.json()['exercises'][0]['prescription']['sets'][0]['target']['metric'] == 'seconds'


@pytest.mark.asyncio
async def test_repeated_routine_starts_continue_latest_assignment(client, fresh_exercise, db, monkeypatch):
    from uuid import uuid4
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    profile=dict(schema_version=1,metric='seconds',load_family='bodyweight',allowed_modes=['bodyweight'],
        weight_basis='none',execution_kind='static',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    fresh_exercise.tracking_profile=profile
    await db.commit()
    monkeypatch.setenv('P111_TRACKING_ENABLED','1')
    context={'physical_key':'hold:floor'}
    target=dict(assignment_id=str(uuid4()),metric='seconds',value=30,load={'mode':'bodyweight'},target_rir=2)
    config={'range':{'minimum':20,'maximum':60,'increment':5},'equipment':{'context':context,'loads':[{'mode':'bodyweight'}]},'retained_targets':{'1':target}}
    routine=await client.post('/workout-routines',json={'name':'Repeated hold','exercises':[
        {'exercise_id':fresh_exercise.id,'order_index':0,'target_sets':1,'set_kinds':['normal'],'tracking_prescription':config}]})
    assert routine.status_code==201,routine.text
    rid=routine.json()['id']
    targets=[]
    for expected, met in [(30,True),(35,True),(40,False),(40,False),(35,None)]:
        started=await client.post(f'/workout-routines/{rid}/start')
        assert started.status_code==201,started.text
        workout=started.json()
        exercise=workout['exercises'][0]
        recommendation=exercise['prescription']['sets'][0]
        shown=recommendation['target']
        assert shown['value']==expected
        targets.append(shown)
        if met is not None:
            snapshot=TrackingSetSnapshot.model_validate(dict(schema_version=1,profile=profile,equipment_context=context,
                target=shown,result=dict(state='performed',load={'mode':'bodyweight'},goal_met=met,effort_level='medium',effort_source='user')))
            added=await client.post(f"/workout-session-exercises/{exercise['id']}/sets",json={
                'performance_snapshot':snapshot.model_dump(mode='json'),'expected_performance_revision':0})
            assert added.status_code==200,added.text
        finish=await client.post(f"/workouts/{workout['id']}/finish")
        assert finish.status_code==200,finish.text
    assert targets[1]['assignment_id']!=targets[0]['assignment_id']
    assert targets[2]['assignment_id']==targets[3]['assignment_id']
    active=await client.post('/workouts/start',json={'source':'free'})
    manual=dict(target,assignment_id=str(uuid4()),value=25)
    current={**config,'manual_targets':{'1':manual}}
    added=await client.post(f"/workouts/{active.json()['id']}/exercises",json={
        'exercise_id':fresh_exercise.id,'tracking_defaults':current})
    assert added.status_code==200,added.text
    current_target=added.json()['exercises'][0]['prescription']['sets'][0]
    assert current_target['target']['value']==25
    assert current_target['target']['assignment_id']==manual['assignment_id']
    assert current_target['misses']==0
    saved=await client.post(f"/workouts/{active.json()['id']}/save-as-routine",json={'name':'Manual seed'})
    assert saved.status_code==201,saved.text
    template=saved.json()['exercises'][0]['tracking_prescription']
    assert 'manual_targets' not in template
    assert template['retained_targets']['1']['value']==25

@pytest.mark.asyncio
async def test_invalid_configuration_is_422_before_routine_persistence(client,fresh_exercise):
    response=await client.post('/workout-routines',json={'name':'Invalid hold','exercises':[
        {'exercise_id':fresh_exercise.id,'order_index':0,'target_sets':1,'set_kinds':['normal'],
         'tracking_prescription':{'retained_targets':{'not-an-ordinal':{}}}}]})
    assert response.status_code==422,response.text

@pytest.mark.asyncio
@pytest.mark.parametrize('config',[None,{}])
async def test_empty_and_nullable_routine_configuration_roundtrip(client,fresh_exercise,db,config):
    fresh_exercise.tracking_profile=dict(schema_version=1,metric='seconds',load_family='bodyweight',
        allowed_modes=['bodyweight'],weight_basis='none',execution_kind='static',
        regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    await db.commit()
    response=await client.post('/workout-routines',json={'name':'Unseeded hold','exercises':[
        {'exercise_id':fresh_exercise.id,'order_index':0,'target_sets':1,'set_kinds':['normal'],'tracking_prescription':config}]})
    assert response.status_code==201,response.text
    assert response.json()['exercises'][0]['tracking_prescription']==config
    started=await client.post(f"/workout-routines/{response.json()['id']}/start")
    assert started.status_code==201,started.text
    assert started.json()['exercises'][0]['tracking_defaults']==config
    assert started.json()['exercises'][0]['prescription']['sets'][0]['target'] is None

@pytest.mark.asyncio
async def test_no_basis_survives_start_and_restart(client, auth_headers, fresh_exercise, db, monkeypatch):
    monkeypatch.setenv('P111_TRACKING_ENABLED','1')
    from api.schemas.exercise_tracking import TrackingProfile
    fresh_exercise.tracking_profile = dict(schema_version=1,metric='seconds',load_family='bodyweight',
        allowed_modes=['bodyweight'],weight_basis='none',execution_kind='static',
        regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    await db.commit()
    workout=(await client.post('/workouts/start',headers=auth_headers,json={'source':'free'})).json()
    response=await client.post(f"/workouts/{workout['id']}/exercises",headers=auth_headers,json={'exercise_id':fresh_exercise.id})
    assert response.status_code==200,response.text
    item=response.json()['exercises'][-1]
    assert item['prescription']['scheme']=='metric_position'
    assert all(s['target'] is None for s in item['prescription']['sets'])
    again=await client.get(f"/workouts/{workout['id']}",headers=auth_headers)
    assert again.json()['exercises'][-1]['prescription']==item['prescription']


@pytest.mark.asyncio
async def test_goal_snapshot_survives_plan_edit(client, auth_headers, fresh_exercise, db):
    from uuid import uuid4
    from api.services.models import WorkoutPlan, WorkoutPlanExercise
    profile=dict(schema_version=1,metric='seconds',load_family='bodyweight',allowed_modes=['bodyweight'],
        weight_basis='none',execution_kind='static',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    fresh_exercise.tracking_profile=profile
    await db.commit()
    target=dict(assignment_id=str(uuid4()),metric='seconds',value=33,load={'mode':'bodyweight'},target_rir=2)
    config={'range':{'minimum':20,'maximum':60,'increment':5},'equipment':{
        'context':{'physical_key':'bodyweight:floor'},'loads':[{'mode':'bodyweight'}]},'retained_targets':{'1':target}}
    routine=await client.post('/workout-routines',headers=auth_headers,json={'name':'Hold', 'exercises':[
        {'exercise_id':fresh_exercise.id,'order_index':0,'target_sets':1,'set_kinds':['normal'],
         'tracking_prescription':config}]})
    assert routine.status_code==201,routine.text
    routine=routine.json()
    started=await client.post(f"/workout-routines/{routine['id']}/start",headers=auth_headers)
    assert started.status_code==201,started.text
    workout=started.json()
    initial=workout['exercises'][0]['prescription']
    from api.schemas.exercise_tracking import TrackingTarget
    assert initial['sets'][0]['target']==TrackingTarget.model_validate(target).model_dump(mode='json')
    config['retained_targets']['1']=dict(target,assignment_id=str(uuid4()),value=50)
    changed=await client.patch(f"/workout-routines/{routine['id']}",headers=auth_headers,json={'base_revision':routine['revision'],'exercises':[
        {'exercise_id':fresh_exercise.id,'order_index':0,'target_sets':1,'set_kinds':['normal'],'tracking_prescription':config}]})
    assert changed.status_code==200,changed.text
    reread=await client.get(f"/workouts/{workout['id']}",headers=auth_headers)
    assert reread.json()['exercises'][0]['prescription']==initial
    auto=await client.get(f"/workout-session-exercises/{workout['exercises'][0]['id']}/autoprogression",headers=auth_headers)
    assert auto.status_code==200,auto.text
    assert auto.json()['prescription']==initial
    saved=await client.post(f"/workouts/{workout['id']}/save-as-routine",headers=auth_headers,json={'name':'Saved hold'})
    assert saved.status_code==201,saved.text
    assert saved.json()['exercises'][0]['tracking_prescription']['retained_targets']['1']['value']==33


@pytest.mark.asyncio
async def test_started_plan_goal_is_independent_of_plan_mutation(client, auth_headers, seeded_plan, db):
    from api.services.models import Exercise
    from uuid import uuid4
    from sqlalchemy import select
    from api.services.models import WorkoutPlanExercise
    item=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==seeded_plan.id))
    exercise=await db.get(Exercise,item.exercise_id)
    exercise.tracking_profile=dict(schema_version=1,metric='steps',load_family='external',allowed_modes=['external_weight'],
        weight_basis='total',execution_kind='dynamic',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    target=dict(assignment_id=str(uuid4()),metric='steps',value=35,load={'mode':'external_weight','weight_kg':12},target_rir=2)
    item.tracking_prescription={'range':{'minimum':20,'maximum':40,'increment':5},'equipment':{
        'context':{'physical_key':'carry:total'},'loads':[target['load']]},'retained_targets':{'1':target}}
    await db.commit()
    from api.services.progression.repository import load_next_prescription
    assert await load_next_prescription(db,seeded_plan.app_user_id,exercise.id) is None
    await db.commit()
    response=await client.post('/workouts/start',headers=auth_headers,json={'source':'free','plan_id':seeded_plan.id})
    assert response.status_code==200,response.text
    workout=(await client.get(f"/workouts/{response.json()['id']}",headers=auth_headers)).json()
    original=workout['exercises'][0]['prescription']
    assert original['sets'][0]['target']['value']==35
    item.tracking_prescription={'range':{'minimum':50,'maximum':100,'increment':10}}
    await db.commit()
    again=await client.get(f"/workouts/{workout['id']}",headers=auth_headers)
    assert again.json()['exercises'][0]['prescription']==original


@pytest.mark.asyncio
async def test_full_history_working_coordinates_and_edit_replay(db, test_user, fresh_exercise):
    import json
    from pathlib import Path
    from copy import deepcopy
    from datetime import datetime, timedelta, timezone
    from api.services.models import WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet
    from api.services.progression.metric_repository import load_metric_history
    from api.services.exercise_tracking.compatibility import recommendation_key
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    raw=json.loads((Path(__file__).parents[1]/'fixtures/p111_tracking_golden.json').read_text())['progression'][0]['context']['history'][0]['snapshot']
    last=None
    for i in range(15):
        workout=WorkoutSession(app_user_id=test_user.id,source='free',status='finished',
            started_at=datetime.now(timezone.utc),finished_at=datetime.now(timezone.utc)+timedelta(seconds=i))
        db.add(workout)
        await db.flush()
        exercise=WorkoutSessionExercise(workout_session_id=workout.id,exercise_id=fresh_exercise.id,order_index=1)
        db.add(exercise)
        await db.flush()
        db.add(WorkoutSessionSet(workout_session_exercise_id=exercise.id,set_number=1,set_type='warmup',performance_snapshot=deepcopy(raw)))
        last=WorkoutSessionSet(workout_session_exercise_id=exercise.id,set_number=3,set_type='normal',performance_snapshot=deepcopy(raw))
        db.add(last)
        db.add(WorkoutSessionSet(workout_session_exercise_id=exercise.id,set_number=4,set_type='normal'))
        db.add(WorkoutSessionSet(workout_session_exercise_id=exercise.id,set_number=6,set_type='normal',performance_snapshot=deepcopy(raw)))
    await db.flush()
    key=recommendation_key(TrackingSetSnapshot.model_validate(raw))
    facts=await load_metric_history(db,test_user.id,fresh_exercise.id,key,(1,2,3))
    assert len(facts)==30
    assert {f.working_ordinal for f in facts}=={1,3}
    assert await load_metric_history(db,test_user.id+100000,fresh_exercise.id,key,(1,3))==()
    await db.delete(last)
    await db.flush()
    edited=await load_metric_history(db,test_user.id,fresh_exercise.id,key,(1,2,3))
    assert len(edited)==29
    assert edited[-1].working_ordinal==2
    await db.commit()
