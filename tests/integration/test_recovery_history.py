"""HTTP serialization and unchanged snapshots for recovery after a layoff."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select
from app.database import SessionLocal
from api.services.models import Exercise, WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet
from api.services.fatigue.service import compute_readiness


async def seed_legacy(owner, times):
    async with SessionLocal() as db:
        exercise=Exercise(name='Recovery '+uuid4().hex,category='base',difficulty='beginner',
            source='custom',app_user_id=owner,main_muscle_group='chest')
        db.add(exercise)
        await db.flush()
        ids=[]
        for at in times:
            workout=WorkoutSession(app_user_id=owner,source='free',started_at=at,status='finished')
            db.add(workout)
            await db.flush()
            occurrence=WorkoutSessionExercise(workout_session_id=workout.id,exercise_id=exercise.id,order_index=0)
            db.add(occurrence)
            await db.flush()
            record=WorkoutSessionSet(workout_session_exercise_id=occurrence.id,set_number=1,
                set_type='normal',weight=20,reps=10,effort_level='medium',is_completed=True)
            db.add(record)
            await db.flush()
            ids.append(record.id)
        await db.commit()
        return ids


async def test_http_recovers_legacy_return_without_rewriting_records(client,auth_headers,test_user,monkeypatch):
    monkeypatch.setenv('P111_FATIGUE_MODE','active')
    returned=datetime.now(timezone.utc)-timedelta(days=1)
    ids=await seed_legacy(test_user.id,[returned-timedelta(days=d) for d in (60,57,54,51,48,45,42,39)]+[returned])
    response=await client.get('/progress/readiness',headers=auth_headers)
    assert response.status_code==200,response.text
    payload=response.json()
    assert payload['recovery']['state']=='returning'
    assert payload['recovery']['source']=='legacy'
    assert payload['recovery']['gap_days']==39
    assert payload['recovery']['legacy_sets']==1
    assert payload['systemic']['z'] is not None
    assert payload['muscular']['chest']['days_since_load']>=1
    async with SessionLocal() as db:
        records=(await db.execute(select(WorkoutSessionSet).where(WorkoutSessionSet.id.in_(ids)))).scalars().all()
        assert len(records)==9
        assert all(r.performance_snapshot is None and r.weight==20 and r.reps==10 for r in records)
        automatic=await compute_readiness(db,test_user.id)
        assert automatic.systemic.z is None
        assert automatic.progression.chronic_level==0


async def test_http_empty_account_reports_no_history(client,auth_headers,monkeypatch):
    monkeypatch.setenv('P111_FATIGUE_MODE','active')
    response=await client.get('/progress/readiness',headers=auth_headers)
    assert response.status_code==200,response.text
    assert response.json()['recovery']['state']=='no_history'
