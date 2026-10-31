from datetime import datetime,timezone
from api.services.fatigue.service import load_tracking_events
from api.schemas.exercise_tracking import P111_FATIGUE_MODEL_VERSION
from app.database import SessionLocal

async def test_history_is_owner_scoped(test_user):
    async with SessionLocal() as db:
        result=await load_tracking_events(db,test_user.id,now=datetime.now(timezone.utc),model_version=P111_FATIGUE_MODEL_VERSION)
        assert result.owner_id==test_user.id
        assert result.events==[]
import json
from pathlib import Path
from copy import deepcopy
from datetime import timedelta
from uuid import uuid4
import pytest
from api.services.models import Exercise,WorkoutSession,WorkoutSessionExercise,WorkoutSessionSet,UserAnthropometry
from api.services.fatigue.service import summarize_tracking_events

NOW=datetime(2026,10,31,tzinfo=timezone.utc)
G=json.loads((Path(__file__).parents[1]/'fixtures/p111_tracking_golden.json').read_text(encoding='utf-8'))

async def seed(db,owner,exercise,at,snapshot,mass=None,context=None,uid=None):
    w=WorkoutSession(app_user_id=owner,source='free',started_at=at,status='finished',analytics_snapshot={'body_mass':mass} if mass else None)
    db.add(w);await db.flush()
    e=WorkoutSessionExercise(workout_session_id=w.id,exercise_id=exercise.id,order_index=0)
    db.add(e);await db.flush()
    r=WorkoutSessionSet(workout_session_exercise_id=e.id,set_number=1,set_type='normal',
        client_uuid=uid or str(uuid4()),performance_snapshot=snapshot,performance_revision=4,
        analytics_load_snapshot=context,is_completed=False)
    db.add(r);await db.flush();return w,r

async def test_full_history_reference_and_saved_mass_are_immutable(test_user):
    async with SessionLocal() as db:
        ex=Exercise(name='Task12 '+uuid4().hex,category='base',difficulty='beginner',
            source='custom',app_user_id=test_user.id,main_muscle_group='chest')
        db.add(ex);await db.flush()
        case=deepcopy(G['regional'][-1])
        s=case['snapshot'];mass=case['body_mass'];context=case['load_context']
        mass['measured_on']='2026-08-01'
        # Earliest compatible candidate is outside the 35-day reporting window.
        old_mass=deepcopy(mass);old_mass['weight_kg']=60
        await seed(db,test_user.id,ex,NOW-timedelta(days=60),s,old_mass,context)
        workout,r=await seed(db,test_user.id,ex,NOW,s,mass,context)
        future=await seed(db,test_user.id,ex,NOW+timedelta(days=1),s,mass,context)
        loaded=await load_tracking_events(db,test_user.id,now=NOW,model_version=P111_FATIGUE_MODEL_VERSION)
        before=summarize_tracking_events(loaded,now=NOW)
        assert len(loaded.events)==1
        assert loaded.events[0].regions[0].reference_source=='first_observation'
        assert loaded.events[0].regions[0].value_cu==pytest.approx(80/60)
        assert before.mechanical.status=='complete'
        await db.commit()
        # Current journal and catalog/profile changes must not reinterpret saved mass.
        db.add(UserAnthropometry(app_user_id=test_user.id,weight=140,measured_on=NOW.date()))
        ex.tracking_profile=None
        await db.commit()
        after=summarize_tracking_events(await load_tracking_events(db,test_user.id,now=NOW,model_version=P111_FATIGUE_MODEL_VERSION),now=NOW)
        assert after.mechanical==before.mechanical
        assert after.regions==before.regions
        # A late earlier import cannot rewrite the already committed denominator.
        earlier=deepcopy(mass);earlier['weight_kg']=40;earlier['measured_on']='2026-08-01'
        await seed(db,test_user.id,ex,NOW-timedelta(days=80),s,earlier,context)
        await db.commit()
        final=await load_tracking_events(db,test_user.id,now=NOW,model_version=P111_FATIGUE_MODEL_VERSION)
        assert final.events[0].regions==loaded.events[0].regions
        assert not (await load_tracking_events(db,test_user.id+999999,now=NOW,model_version=P111_FATIGUE_MODEL_VERSION)).events

async def test_http_readiness_commits_reference_and_serializes_uncertainty(client,auth_headers,test_user,monkeypatch):
    from sqlalchemy import select
    from api.services.models import ExerciseLoadReference
    monkeypatch.setenv('P111_FATIGUE_MODE','shadow')
    at=datetime.now(timezone.utc)-timedelta(hours=1)
    async with SessionLocal() as db:
        ex=Exercise(name='Task12 HTTP '+uuid4().hex,category='base',difficulty='beginner',source='custom',app_user_id=test_user.id,main_muscle_group='chest')
        db.add(ex);await db.flush();exercise_id=ex.id
        case=deepcopy(G['regional'][-1]);mass=case['body_mass'];mass['measured_on']=(at-timedelta(days=100)).date().isoformat()
        await seed(db,test_user.id,ex,at,case['snapshot'],mass,case['load_context'])
        timed=deepcopy(next(c['snapshot'] for c in G['fatigue'] if c['snapshot']['profile']['metric']=='seconds'))
        timed['profile']['regional_profile']=dict(known=True,regions={'knee':1},source='verified',revision=1)
        # Another physical context exercises interval aggregation independently.
        timed['equipment_context']['physical_key']='task12:http:hold'
        await seed(db,test_user.id,ex,at,timed)
        await db.commit()
    response=await client.get('/progress/readiness',headers=auth_headers)
    assert response.status_code==200,response.text
    payload=response.json()
    assert payload['tracking']['mechanical']['status']=='partial'
    assert payload['tracking']['comparability']['can_postpone_deload'] is False
    assert any(r['upper_open'] for r in payload['tracking']['regions'])
    async with SessionLocal() as db:
        refs=list((await db.execute(select(ExerciseLoadReference).where(ExerciseLoadReference.owner==test_user.id))).scalars())
        assert refs
        before={(r.physical_key,r.value_kg,r.source_set_uuid) for r in refs}
        ex=await db.get(Exercise,exercise_id)
        earlier=deepcopy(mass);earlier['weight_kg']=40
        await seed(db,test_user.id,ex,at-timedelta(days=60),case['snapshot'],earlier,case['load_context'])
        await db.commit()
    assert (await client.get('/progress/readiness',headers=auth_headers)).status_code==200
    async with SessionLocal() as db:
        refs=list((await db.execute(select(ExerciseLoadReference).where(ExerciseLoadReference.owner==test_user.id))).scalars())
        assert {(r.physical_key,r.value_kg,r.source_set_uuid) for r in refs}==before
