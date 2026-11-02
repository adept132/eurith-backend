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
