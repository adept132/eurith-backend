"""Task 13 contracts; Task 22 extends this acceptance file."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import pytest
from sqlalchemy import event, update
from app.database import engine
from api.services.models import (Exercise, WorkoutSession, WorkoutSessionExercise,
    WorkoutSessionSet, BandSet, BandSetOrderVersion, AnalyticsRecordProjection, AnalyticsState)
from api.services.analytics.repository import load_facts
from api.services.analytics.types import AnalyticsQuery
from api.services.analytics.state import mark_dirty
from api.services.analytics.rebuild import rebuild_user, active_records
from tests.test_tracking_records import snapshot


@pytest.mark.asyncio
async def test_native_analytics_query_budget_one_and_twenty_exercises(db, test_user):
    set_id, band_id = uuid4(), uuid4()
    archived=datetime.now(timezone.utc)-timedelta(days=1)
    db.add(BandSet(id=set_id,app_user_id=test_user.id,name='archived',ownership='personal',deleted_at=archived))
    await db.flush()
    db.add(BandSetOrderVersion(set_id=set_id,order_revision=1,band_ids=[str(band_id)]))
    load={'mode':'band_assistance','band':{'set_id':str(set_id),'band_id':str(band_id),
        'order_revision':1,'position':0,'label':'saved'}}
    snap=snapshot(30,metric='reps',load=load)
    exs=[Exercise(name=f'native-{uuid4()}',category='base',main_muscle_group='chest',
        difficulty='beginner',equipment_needed=[],source='custom',app_user_id=test_user.id) for _ in range(20)]
    db.add_all(exs)
    workout=WorkoutSession(app_user_id=test_user.id,source='free',status='finished',
        started_at=archived,finished_at=archived+timedelta(hours=1))
    db.add(workout);await db.flush()
    for ex in exs:
        inst=WorkoutSessionExercise(workout_session_id=workout.id,exercise_id=ex.id,order_index=0)
        db.add(inst);await db.flush()
        db.add_all([WorkoutSessionSet(workout_session_exercise_id=inst.id,set_number=i,
            set_type='normal',is_completed=False,performance_snapshot=snap,client_uuid=str(uuid4())) for i in range(1,4)])
    await db.commit()
    counts=[]
    for size in (1,20):
        statements=[]
        def capture(conn,cursor,sql,params,context,many): statements.append(sql)
        event.listen(engine.sync_engine,'before_cursor_execute',capture)
        try:
            facts=await load_facts(db,test_user.id,AnalyticsQuery(period='all'),exercise_ids={e.id for e in exs[:size]})
        finally:
            event.remove(engine.sync_engine,'before_cursor_execute',capture)
        counts.append(len(statements))
        assert len(facts.graph_sets)==size*3
        assert facts.band_orders[(set_id,1)]==(band_id,)
        assert all(f.set_uuid for f in facts.graph_sets)
    assert counts==[7,7]


@pytest.mark.asyncio
async def test_native_rebuild_reuses_revision_generation_and_corrects_history(db,test_user,fresh_exercise):
    rows=[]
    for index,value in enumerate((30,40)):
        at=datetime.now(timezone.utc)-timedelta(days=3-index)
        workout=WorkoutSession(app_user_id=test_user.id,source='free',status='finished',started_at=at,finished_at=at+timedelta(hours=1))
        db.add(workout);await db.flush()
        inst=WorkoutSessionExercise(workout_session_id=workout.id,exercise_id=fresh_exercise.id,order_index=0)
        db.add(inst);await db.flush()
        fact=WorkoutSessionSet(workout_session_exercise_id=inst.id,set_number=1,set_type='normal',
            is_completed=False,performance_snapshot=snapshot(value),client_uuid=str(uuid4()))
        db.add(fact);await db.flush();rows.append(fact.id)
    await mark_dirty(db,test_user.id);await db.commit()
    built=await rebuild_user(db,test_user.id)
    payload=await active_records(db,test_user.id,fresh_exercise.id,'all')
    assert payload['rules_version']=='p1-08-v1'
    assert payload['tracking']['tracking_rules_version']=='p1-11-records-v1'
    assert len(payload['tracking']['events'])==1
    await db.commit()
    repeated=await rebuild_user(db,test_user.id)
    assert repeated['generation']==built['generation']
    await db.execute(update(WorkoutSessionSet).where(WorkoutSessionSet.id==rows[0]).values(performance_snapshot=snapshot(50)))
    await mark_dirty(db,test_user.id);await db.commit()
    corrected=await rebuild_user(db,test_user.id)
    assert corrected['generation']!=built['generation']
    payload=await active_records(db,test_user.id,fresh_exercise.id,'all')
    assert payload['tracking']['events']==[]
    assert payload['tracking']['frontier'][0]['dose']['value']==50
    # A pre-P1-11 generation at the same source revision must be upgraded once.
    payload.pop('tracking')
    await db.execute(update(AnalyticsRecordProjection).where(
        AnalyticsRecordProjection.app_user_id==test_user.id,
        AnalyticsRecordProjection.generation==corrected['generation']).values(payload=payload))
    await db.execute(update(AnalyticsState).where(AnalyticsState.app_user_id==test_user.id).values(cursor={}))
    await db.commit()
    upgraded=await rebuild_user(db,test_user.id)
    payload=await active_records(db,test_user.id,fresh_exercise.id,'all')
    assert 'tracking' in payload
    assert upgraded['generation']!=corrected['generation']
    assert upgraded['source_revision']==corrected['source_revision']
    await db.commit()
    repeated_upgrade=await rebuild_user(db,test_user.id)
    assert repeated_upgrade['generation']==upgraded['generation']
