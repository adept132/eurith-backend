import pytest
from uuid import uuid4
from datetime import datetime, timezone, timedelta
from api.services.models import Exercise, WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet, UserObservation

def draft(source,**kw):
    return dict(source_exercise_id=source,context_kind='generator_draft',draft_slot=dict(planned_sets=4,remaining_sets=4,metric='reps'),**kw)

@pytest.mark.asyncio
async def test_context_filters_entire_pool_and_is_read_only(client,db,fresh_exercise,test_user,monkeypatch):
    fresh_exercise.main_muscle_group='Грудь';fresh_exercise.action='push'
    candidates=[]
    for i in range(18):
        e=Exercise(app_user_id=test_user.id,source='custom',name=f'{i:02} '+uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Грудь',equipment_needed=[])
        db.add(e);candidates.append(e)
    await db.commit()
    response=await client.post('/exercises/replacements/alternatives',json=draft(fresh_exercise.id))
    assert response.status_code==200,response.text
    data=response.json();ids={d['exercise_id'] for d in data['candidates']}
    assert {e.id for e in candidates}<=ids
    assert data['context']['owner_scope']==f'account:{test_user.id}'
    assert all(d['pain']=='unknown' for d in data['candidates'])
    assert data['fatigue_evidence'] is None
    anchor=data['context']['as_of']
    import api.services.replacements.context as context_module
    class Later(datetime):
        @classmethod
        def now(cls,tz=None): return datetime.fromisoformat(anchor)+timedelta(seconds=2)
    monkeypatch.setattr(context_module,'datetime',Later)
    again=await client.post('/exercises/replacements/alternatives',json=draft(fresh_exercise.id,context_as_of=anchor))
    assert again.json()['candidates'][0]['context_fingerprint']==data['candidates'][0]['context_fingerprint']

@pytest.mark.asyncio
async def test_foreign_source_and_plan_are_404(client,db,fresh_exercise):
    response=await client.post('/exercises/replacements/alternatives',json=draft(2147483000))
    assert response.status_code==404
    body=draft(fresh_exercise.id);body['draft_slot']['source_plan_exercise_id']=2147483000
    assert (await client.post('/exercises/replacements/alternatives',json=body)).status_code==404

@pytest.mark.asyncio
async def test_active_snapshot_replaces_facts_and_validates_server_ids(client,db,fresh_exercise,test_user):
    w=WorkoutSession(app_user_id=test_user.id,client_uuid=str(uuid4()),source='free',status='active',started_at=datetime.now(timezone.utc))
    db.add(w);await db.flush()
    e=WorkoutSessionExercise(workout_session_id=w.id,client_uuid=str(uuid4()),exercise_id=fresh_exercise.id,order_index=0,target_sets=4)
    db.add(e);await db.flush()
    fact=WorkoutSessionSet(workout_session_exercise_id=e.id,client_uuid=str(uuid4()),set_number=1,set_type='normal',weight=40,reps=8,is_completed=True)
    db.add(fact);await db.commit()
    body=dict(source_exercise_id=fresh_exercise.id,context_kind='active_session',workout_uuid=w.client_uuid,source_session_exercise_uuid=e.client_uuid)
    response=await client.post('/exercises/replacements/alternatives',json=body)
    assert response.status_code==200,response.text
    assert response.json()['context']['slot']['remaining_sets']==3
    body['active_snapshot']=dict(client_uuid=w.client_uuid,server_id=w.id,source='free',status='active',started_at=w.started_at.isoformat(),exercises=[dict(client_uuid=e.client_uuid,server_id=e.id,exercise_id=fresh_exercise.id,order_index=0,target_sets=4,sets=[])])
    response=await client.post('/exercises/replacements/alternatives',json=body)
    assert response.status_code==200,response.text
    assert response.json()['context']['slot']['remaining_sets']==4
    assert response.json()['fatigue_evidence']['historical_events']==[]
    body['active_snapshot']['exercises'][0]['sets']=[dict(client_uuid=str(uuid4()),server_id=2147483000,set_number=1)]
    assert (await client.post('/exercises/replacements/alternatives',json=body)).status_code==404

@pytest.mark.asyncio
async def test_stale_pain_does_not_become_current(client,db,fresh_exercise,test_user):
    from api.services.readiness.params import PAIN_ACTIVE_DAYS
    db.add(UserObservation(app_user_id=test_user.id,client_uuid=str(uuid4()),kind='pain',subject='chest',value=2,source='checkin',observed_at=datetime.now(timezone.utc)-timedelta(days=PAIN_ACTIVE_DAYS+1)))
    await db.commit()
    response=await client.post('/exercises/replacements/alternatives',json=draft(fresh_exercise.id))
    assert response.status_code==200,response.text
    assert all(c['pain']=='unknown' for c in response.json()['candidates'])


@pytest.mark.asyncio
async def test_disabled_checkin_does_not_restore_saved_pain(client,db,fresh_exercise,test_user):
    from api.services.models import AppUserProfile
    from sqlalchemy import select
    fresh_exercise.main_muscle_group='Грудь'
    other=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Грудь',equipment_needed=[])
    db.add(other)
    profile=(await db.scalars(select(AppUserProfile).where(AppUserProfile.app_user_id==test_user.id))).first()
    if profile is None:
        profile=AppUserProfile(app_user_id=test_user.id);db.add(profile)
    profile.settings={**(profile.settings or {}),'readiness':{'checkin_enabled':False}}
    now=datetime.now(timezone.utc)
    w=WorkoutSession(app_user_id=test_user.id,client_uuid=str(uuid4()),source='free',status='active',started_at=now)
    db.add(w);await db.flush()
    e=WorkoutSessionExercise(workout_session_id=w.id,client_uuid=str(uuid4()),exercise_id=fresh_exercise.id,order_index=0,target_sets=4)
    db.add(e)
    db.add(UserObservation(app_user_id=test_user.id,client_uuid=str(uuid4()),kind='pain',subject='chest',value=2,source='checkin',observed_at=now))
    await db.commit()
    response=await client.post('/exercises/replacements/alternatives',json=dict(source_exercise_id=fresh_exercise.id,context_kind='active_session',workout_uuid=w.client_uuid,source_session_exercise_uuid=e.client_uuid))
    assert response.status_code==200,response.text
    candidate=next(c for c in response.json()['candidates'] if c['exercise_id']==other.id)
    assert candidate['pain']=='unknown'
    assert 'pain_incomplete' in candidate['reason_codes']

@pytest.mark.asyncio
async def test_non_midnight_history_and_query_count(client,db,fresh_exercise,test_user):
    from sqlalchemy import event
    from app.database import engine
    fresh_exercise.main_muscle_group='Грудь'
    other=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Грудь',equipment_needed=[])
    db.add(other);await db.flush()
    at=datetime.now(timezone.utc)-timedelta(days=2,hours=3,minutes=7,seconds=13,microseconds=123456)
    w=WorkoutSession(app_user_id=test_user.id,client_uuid=str(uuid4()),source='free',status='finished',started_at=at-timedelta(hours=1),finished_at=at)
    db.add(w);await db.flush()
    e=WorkoutSessionExercise(workout_session_id=w.id,exercise_id=other.id,order_index=0)
    db.add(e);await db.flush()
    db.add(WorkoutSessionSet(workout_session_exercise_id=e.id,client_uuid=str(uuid4()),set_number=1,set_type='normal',weight=40,reps=8,is_completed=True))
    await db.commit()
    statements=[]
    def capture(conn,cursor,statement,parameters,context,executemany): statements.append(statement)
    event.listen(engine.sync_engine,'before_cursor_execute',capture)
    try:
        response=await client.post('/exercises/replacements/alternatives',json=draft(fresh_exercise.id))
    finally: event.remove(engine.sync_engine,'before_cursor_execute',capture)
    assert response.status_code==200,response.text
    data=response.json();candidate=next(c for c in data['candidates'] if c['exercise_id']==other.id)
    assert candidate['history']=='recent'
    assert 2<data['context']['history_by_exercise'][str(other.id)]<3
    assert all(s.lstrip().lower().startswith('select') for s in statements)
    # One batched history query, even with the whole catalog candidate pool.
    assert len([s for s in statements if 'workout_sessions.finished_at' in s and 'JOIN workout_session_sets' in s])==1

@pytest.mark.asyncio
async def test_typed_metric_history_keeps_its_metric(client,db,fresh_exercise,test_user):
    profile=dict(schema_version=1,metric='seconds',load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='none',execution_kind='static',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    fresh_exercise.main_muscle_group='Грудь'
    other=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Грудь',equipment_needed=[],tracking_profile=profile)
    db.add(other);await db.commit()
    response=await client.post('/exercises/replacements/alternatives',json=draft(fresh_exercise.id))
    assert response.status_code==200,response.text
    candidate=next(c for c in response.json()['candidates'] if c['exercise_id']==other.id)
    assert candidate['exercise']['tracking_profile']['metric']=='seconds'
    assert candidate['history']=='none'


async def fatigue_fixture(db,user,exercise):
    from copy import deepcopy
    profile=dict(schema_version=1,metric='reps',load_family='external',allowed_modes=['external_weight'],weight_basis='total',execution_kind='dynamic',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    exercise.main_muscle_group='Грудь'
    now=datetime.now(timezone.utc)
    snapshot=dict(schema_version=1,profile=profile,equipment_context={'physical_key':'test:floor'},result=dict(state='performed',load={'mode':'external_weight','weight_kg':40},actual_reps=8,effort_level='medium',effort_source='user'))
    for day,count in [(20,1),(0,30)]:
        w=WorkoutSession(app_user_id=user.id,client_uuid=str(uuid4()),source='free',status='finished',started_at=now-timedelta(days=day),finished_at=now-timedelta(days=day))
        db.add(w);await db.flush()
        e=WorkoutSessionExercise(workout_session_id=w.id,exercise_id=exercise.id,order_index=0)
        db.add(e);await db.flush()
        for n in range(count):
            db.add(WorkoutSessionSet(workout_session_exercise_id=e.id,client_uuid=str(uuid4()),set_number=n+1,set_type='normal',weight=40,reps=8,effort_level='medium',is_completed=True,performance_snapshot=deepcopy(snapshot)))
    await db.commit()
    return now,snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['pending','skipped','warmup','child','anomaly'])
async def test_nonworking_canonical_facts_preserve_fatigue(db,test_user,fresh_exercise,monkeypatch,kind):
    from copy import deepcopy
    from api.services.fatigue.service import load_replacement_fatigue_evidence
    monkeypatch.setenv('P111_FATIGUE_MODE','legacy')
    now,canonical=await fatigue_fixture(db,test_user,fresh_exercise)
    baseline=await load_replacement_fatigue_evidence(db,test_user.id,now=now)
    assert baseline['fatigued_muscles']==['chest']
    raw=dict(client_uuid=str(uuid4()),set_type='normal',weight=40,reps=8,is_completed=True,performance_snapshot=deepcopy(canonical))
    if kind in ('pending','skipped'): raw['performance_snapshot']['result']={'state':kind}
    elif kind=='warmup': raw['set_type']='warmup';raw['performance_snapshot']['profile']['metric']='seconds'
    elif kind=='child': raw['parent_client_uuid']='parent';raw['performance_snapshot']['profile']['metric']='seconds'
    else: raw['is_anomalous']=True;raw['performance_snapshot']['profile']['metric']='seconds'
    local=dict(client_uuid=str(uuid4()),started_at=now.isoformat(),exercises=[dict(exercise_id=fresh_exercise.id,sets=[raw])])
    evidence=await load_replacement_fatigue_evidence(db,test_user.id,now=now,active_workout_uuid=local['client_uuid'],active_snapshot=local)
    assert evidence['fatigued_muscles']==baseline['fatigued_muscles']
    assert 'fatigue_tracking_input_required' not in evidence['completeness']


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['performed','pending','warmup','child','anomaly'])
async def test_active_model_local_legacy_admission_matches_persisted(db,test_user,fresh_exercise,monkeypatch,kind):
    from api.services.fatigue.service import load_replacement_fatigue_evidence
    monkeypatch.setenv('P111_FATIGUE_MODE','active')
    now,_=await fatigue_fixture(db,test_user,fresh_exercise)
    baseline=await load_replacement_fatigue_evidence(db,test_user.id,now=now)
    assert baseline['fatigued_muscles']==['chest']
    raw=dict(client_uuid=str(uuid4()),set_type='warmup' if kind=='warmup' else 'normal',weight=40,reps=8,is_completed=kind!='pending',is_anomalous=kind=='anomaly')
    if kind=='child': raw['parent_client_uuid']='parent'
    local=dict(client_uuid=str(uuid4()),started_at=now.isoformat(),exercises=[dict(exercise_id=fresh_exercise.id,sets=[raw])])
    before=await load_replacement_fatigue_evidence(db,test_user.id,now=now,active_workout_uuid=local['client_uuid'],active_snapshot=local)
    w=WorkoutSession(app_user_id=test_user.id,client_uuid=local['client_uuid'],source='free',status='active',started_at=now)
    db.add(w);await db.flush()
    e=WorkoutSessionExercise(workout_session_id=w.id,exercise_id=fresh_exercise.id,order_index=0)
    db.add(e);await db.flush()
    parent=None
    if kind=='child':
        parent=WorkoutSessionSet(workout_session_exercise_id=e.id,client_uuid='parent',set_number=1,set_type='warmup',is_completed=False)
        db.add(parent);await db.flush()
    db.add(WorkoutSessionSet(workout_session_exercise_id=e.id,client_uuid=raw['client_uuid'],set_number=2,set_type=raw['set_type'],weight=40,reps=8,is_completed=raw['is_completed'],is_anomalous=raw['is_anomalous'],parent_set_id=parent.id if parent else None))
    await db.commit()
    after=await load_replacement_fatigue_evidence(db,test_user.id,now=now,active_workout_uuid=w.client_uuid)
    expected=[] if kind=='performed' else ['chest']
    assert before['fatigued_muscles']==after['fatigued_muscles']==expected
    assert ('fatigue_mixed_legacy_scale' in before['completeness'])==(kind=='performed')
    assert ('fatigue_mixed_legacy_scale' in after['completeness'])==(kind=='performed')


@pytest.mark.asyncio
async def test_active_model_unknown_dose_preserves_incomplete_muscle_coverage(db,test_user,fresh_exercise,monkeypatch):
    from api.services.fatigue.service import load_replacement_fatigue_evidence
    monkeypatch.setenv('P111_FATIGUE_MODE','active')
    now,snapshot=await fatigue_fixture(db,test_user,fresh_exercise)
    snapshot['result']['actual_reps']=None
    raw=dict(client_uuid=str(uuid4()),set_type='normal',is_completed=True,performance_snapshot=snapshot)
    local=dict(client_uuid=str(uuid4()),started_at=now.isoformat(),exercises=[dict(exercise_id=fresh_exercise.id,sets=[raw])])
    evidence=await load_replacement_fatigue_evidence(db,test_user.id,now=now,active_workout_uuid=local['client_uuid'],active_snapshot=local)
    assert evidence['fatigued_muscles']==[]
    assert 'fatigue_muscle_coverage_incomplete' in evidence['completeness']

@pytest.mark.asyncio
async def test_adopted_owned_server_workout_new_local_uuid_before_first_sync(client,db,fresh_exercise,test_user):
    w=WorkoutSession(app_user_id=test_user.id,source='free',status='active',started_at=datetime.now(timezone.utc))
    db.add(w);await db.flush()
    e=WorkoutSessionExercise(workout_session_id=w.id,exercise_id=fresh_exercise.id,order_index=0,target_sets=4)
    db.add(e);await db.flush()
    f=WorkoutSessionSet(workout_session_exercise_id=e.id,set_number=1,set_type='normal',weight=40,reps=8,is_completed=True)
    db.add(f);await db.commit()
    local_uuid,ex_uuid,set_uuid=map(lambda _:str(uuid4()),range(3))
    body=dict(source_exercise_id=fresh_exercise.id,context_kind='active_session',workout_uuid=local_uuid,source_session_exercise_uuid=ex_uuid,
        active_snapshot=dict(client_uuid=local_uuid,server_id=w.id,source='free',status='active',started_at=w.started_at.isoformat(),
            exercises=[dict(client_uuid=ex_uuid,server_id=e.id,exercise_id=fresh_exercise.id,order_index=0,target_sets=4,
                sets=[dict(client_uuid=set_uuid,server_id=f.id,set_number=1,set_type='normal',weight=40,reps=8,is_completed=True)])]))
    r=await client.post('/exercises/replacements/alternatives',json=body)
    assert r.status_code==200,r.text
    data=r.json()
    assert data['context']['slot']['remaining_sets']==3
    evidence=data['fatigue_evidence']
    assert evidence['historical_events']==[]
    assert len(evidence['active_events'])==1
    assert evidence['params']['cold_start_days']==14
    assert evidence['mode'] in {'active','legacy','shadow'}
    body['active_snapshot']['server_id']=2147483000
    assert (await client.post('/exercises/replacements/alternatives',json=body)).status_code==404
    from api.services.models import AppUser
    foreign=AppUser(firebase_uid='foreign-'+uuid4().hex,email=uuid4().hex+'@example.com')
    db.add(foreign);await db.flush()
    foreign_workout=WorkoutSession(app_user_id=foreign.id,client_uuid=str(uuid4()),source='free',status='active',started_at=w.started_at)
    db.add(foreign_workout);await db.commit()
    try:
        body['active_snapshot']['server_id']=foreign_workout.id
        assert (await client.post('/exercises/replacements/alternatives',json=body)).status_code==404
        # An own server alias never authorizes another owner's UUID either.
        body['active_snapshot']['server_id']=w.id
        body['workout_uuid']=body['active_snapshot']['client_uuid']=foreign_workout.client_uuid
        assert (await client.post('/exercises/replacements/alternatives',json=body)).status_code==404
    finally:
        await db.delete(foreign_workout);await db.delete(foreign);await db.commit()
