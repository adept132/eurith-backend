import pytest
from copy import deepcopy

@pytest.mark.asyncio
@pytest.mark.parametrize('performed',[False,True])
async def test_replacement_replans_without_translating_facts(client,fresh_exercise,db,monkeypatch,performed):
    from api.services.models import Exercise
    from uuid import uuid4
    monkeypatch.setenv('P111_TRACKING_ENABLED','1')
    profile=dict(schema_version=1,metric='seconds',load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='none',execution_kind='static',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    fresh_exercise.tracking_profile=profile
    other=Exercise(app_user_id=fresh_exercise.app_user_id,source="custom",name='Crunch '+uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group=fresh_exercise.main_muscle_group,equipment_needed=[],tracking_profile={**profile,'metric':'reps','execution_kind':'dynamic'})
    db.add(other);await db.commit();await db.refresh(other)
    w=(await client.post('/workouts/start',json={'source':'free'})).json()
    target=dict(assignment_id=str(uuid4()),metric='seconds',value=30,load={'mode':'bodyweight'},target_rir=2)
    config={'range':{'minimum':20,'maximum':60,'increment':5},'equipment':{'context':{'physical_key':'hold:floor'},'loads':[{'mode':'bodyweight'}]},'retained_targets':{'1':target}}
    added=await client.post(f"/workouts/{w['id']}/exercises",json={'exercise_id':fresh_exercise.id,'tracking_defaults':config})
    assert added.status_code==200,added.text
    old=added.json()['exercises'][0]
    snapshot=dict(schema_version=1,profile=profile,equipment_context={'physical_key':'hold:floor'},target=target,result=dict(state='performed',load={'mode':'bodyweight'},goal_met=False,effort_level='medium',effort_source='user'))
    if performed:
        fact=await client.post(f"/workout-session-exercises/{old['id']}/sets",json={'performance_snapshot':snapshot,'expected_performance_revision':0})
        assert fact.status_code==200,fact.text
    before=(await client.get(f"/workouts/{w['id']}")).json()['exercises'][0]
    response=await client.post(f"/exercises/sessions/{w['id']}/exercises/{old['id']}/replace",json={'new_exercise_id':other.id})
    assert response.status_code==200,response.text
    detail=(await client.get(f"/workouts/{w['id']}")).json()
    new=next(e for e in detail['exercises'] if e['exercise']['id']==other.id)
    assert new['prescription']['scheme']=='metric_position'
    assert new['prescription']['reason_code']=='no_basis'
    assert new['prescription']['range']=={'minimum':6.0,'maximum':12.0,'increment':1.0}
    assert all(s['target'] is None and s['misses']==0 for s in new['prescription']['sets'])
    assert new['tracking_defaults']['retained_targets']=={}
    if performed:
        saved=next(e for e in detail['exercises'] if e['id']==old['id'])
        assert saved['exercise']['id']==fresh_exercise.id
        assert saved['sets']==before['sets']

@pytest.mark.asyncio
async def test_availability_precedes_score_and_manual_metric_is_visible(client,fresh_exercise,db,test_user):
    from api.services.models import Exercise,AppUserProfile,UserExercisePreference
    from sqlalchemy import select
    from uuid import uuid4
    candidates=[]
    fresh_exercise.main_muscle_group='replacement-'+uuid4().hex
    profile=dict(schema_version=1,metric='steps',load_family='external',allowed_modes=['external_weight'],weight_basis='per_implement',implement_count=2,execution_kind='dynamic',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    for suffix,tracking,action in [('missing',dict(profile,equipment_requirements=['dumbbell']),'hold'),('manual',dict(profile,metric='seconds',load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='none',equipment_requirements=[]),'hold'),('excluded',None,'hold'),('prehab',None,'hinge')]:
        e=Exercise(app_user_id=fresh_exercise.app_user_id,source="custom",name=uuid4().hex+suffix,category='isolation',difficulty='beginner',main_muscle_group=fresh_exercise.main_muscle_group,equipment_needed=[],tracking_profile=tracking,action=action)
        db.add(e);candidates.append(e)
    await db.flush()
    p=(await db.scalars(select(AppUserProfile).where(AppUserProfile.app_user_id==test_user.id))).first()
    if p is None:p=AppUserProfile(app_user_id=test_user.id);db.add(p)
    p.settings={**(p.settings or {}),'locations':['gym'],'prehab_flags':['lower_back']}
    db.add(UserExercisePreference(app_user_id=test_user.id,exercise_id=candidates[2].id,exercise_name=candidates[2].name,preference='disliked'))
    await db.commit()
    response=await client.get(f'/exercises/{fresh_exercise.id}/alternatives')
    assert response.status_code==200,response.text
    ids=[e['id'] for e in response.json()]
    assert candidates[1].id in ids
    for e in (candidates[0],candidates[2],candidates[3]):assert e.id not in ids
    from sqlalchemy import delete
    await db.execute(delete(UserExercisePreference).where(UserExercisePreference.app_user_id==test_user.id))
    await db.commit()

@pytest.mark.asyncio
async def test_synced_empty_replacement_rebuilds_and_reloads(client,fresh_exercise,db,monkeypatch):
    from api.services.models import Exercise
    from tests.integration.test_machine_mode_sync import snapshot
    from uuid import uuid4
    monkeypatch.setenv('P111_TRACKING_ENABLED','1')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1','1')
    profile=dict(schema_version=1,metric='seconds',load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='none',execution_kind='static',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    fresh_exercise.tracking_profile=profile
    other=Exercise(app_user_id=fresh_exercise.app_user_id,source="custom",name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group=fresh_exercise.main_muscle_group,equipment_needed=[],tracking_profile={**profile,'metric':'reps','execution_kind':'dynamic'})
    db.add(other);await db.commit()
    body=snapshot(fresh_exercise.id)
    config={'range':{'minimum':20,'maximum':60,'increment':5},'equipment':{'context':{'physical_key':'old:hold'},'loads':[{'mode':'bodyweight'}]},'retained_targets':{}}
    body['exercises'][0]['tracking_defaults']=config
    first=await client.post('/sync/workouts',json=body)
    assert first.status_code==200,first.text
    body['base_version']=first.json()['sync_version']
    body['exercises'][0]['exercise_id']=other.id
    # Even a stale retained range in the queue cannot migrate to the new identity.
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==200,response.text
    row=response.json()['workout']['exercises'][0]
    assert row['tracking_defaults']['range']=={'minimum':6.0,'maximum':12.0,'increment':1.0}
    assert row['prescription']['reason_code']=='no_basis'
    reread=await client.get(f"/workouts/{response.json()['workout']['id']}")
    assert reread.json()['exercises'][0]['prescription']==row['prescription']

@pytest.mark.asyncio
async def test_replacement_uses_new_exercises_own_compatible_history(client,fresh_exercise,db,monkeypatch):
    from uuid import uuid4
    from api.services.models import Exercise
    monkeypatch.setenv('P111_TRACKING_ENABLED','1')
    profile=dict(schema_version=1,metric='reps',load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='none',execution_kind='dynamic',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    fresh_exercise.tracking_profile=profile
    source=Exercise(app_user_id=fresh_exercise.app_user_id,source="custom",name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group=fresh_exercise.main_muscle_group,equipment_needed=[],tracking_profile={**profile,'metric':'seconds','execution_kind':'static'})
    db.add(source);await db.commit()
    target=dict(assignment_id=str(uuid4()),metric='reps',value=8,load={'mode':'bodyweight'},target_rir=2)
    context={'physical_key':'portable::none:1'}
    defaults={'range':{'minimum':6,'maximum':12,'increment':1},'equipment':{'context':context,'loads':[{'mode':'bodyweight'}]},'retained_targets':{'1':target}}
    previous=(await client.post('/workouts/start',json={'source':'free'})).json()
    added=await client.post(f"/workouts/{previous['id']}/exercises",json={'exercise_id':fresh_exercise.id,'tracking_defaults':defaults})
    row=added.json()['exercises'][0]
    fact=await client.post(f"/workout-session-exercises/{row['id']}/sets",json={'performance_snapshot':dict(schema_version=1,profile=profile,equipment_context=context,target=target,result=dict(state='performed',load={'mode':'bodyweight'},actual_reps=8,effort_level='medium',effort_source='user')),'expected_performance_revision':0})
    assert fact.status_code==200,fact.text
    assert (await client.post(f"/workouts/{previous['id']}/finish")).status_code==200
    active=(await client.post('/workouts/start',json={'source':'free'})).json()
    added=await client.post(f"/workouts/{active['id']}/exercises",json={'exercise_id':source.id})
    row=added.json()['exercises'][0]
    response=await client.post(f"/exercises/sessions/{active['id']}/exercises/{row['id']}/replace",json={'new_exercise_id':fresh_exercise.id})
    assert response.status_code==200,response.text
    new=(await client.get(f"/workouts/{active['id']}")).json()['exercises'][0]
    assert new['prescription']['sets'][0]['target']['value']==9
    assert new['prescription']['sets'][0]['reason_code']=='dose_up'

@pytest.mark.asyncio
async def test_custom_machine_alternative_retains_source(client,fresh_exercise,db,test_user):
    from uuid import uuid4
    import json,os
    from pathlib import Path
    from tests.integration.test_machine_mode_sync import configured
    from api.services.models import Exercise,WorkoutSession
    fresh_exercise.main_muscle_group='replacement-'+uuid4().hex
    custom=Exercise(app_user_id=test_user.id,source='custom',name='Custom machine',category='isolation',difficulty='beginner',main_muscle_group=fresh_exercise.main_muscle_group,equipment_needed=['block_machine'])
    db.add(custom);await db.commit();await db.refresh(custom)
    gym,setup,_=await configured(db,test_user.id,custom.id)
    started=await client.post('/workouts/start',json={'source':'free','gym_profile_id':str(gym.id)})
    assert started.status_code==200,started.text
    wid=started.json()['id']
    workout=await db.get(WorkoutSession,wid);workout.gym_profile_id=gym.id;await db.commit()
    response=await client.get(f'/exercises/{fresh_exercise.id}/alternatives?context_workout_id={wid}')
    assert response.status_code==200,response.text
    candidate=next(row for row in response.json() if row['id']==custom.id)
    capture=os.getenv('TASK19_CAPTURE_CUSTOM_ALTERNATIVE')
    if capture:
        Path(capture).write_text(json.dumps({'alternative':candidate,'gym':{'id':str(gym.id),'equipment':gym.equipment,'bars':[],'discs':[],'steps':[],'name':'Test gym','revision':1,'is_active':True},'setup':{'id':str(setup.id),'gym_id':str(gym.id),'exercise_id':custom.id,'exercise_source':'user','mode':'stack','is_available':True,'is_preferred':True,'step_value':5,'step_unit':'kg','loading_sides':1,'base_weight':None,'weight_basis':'displayed','plate_inventory':None,'revision':1}},indent=2),encoding='utf-8')
    assert candidate['source']=='custom'
    assert candidate['exercise_source']=='user'
