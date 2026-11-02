from datetime import date, timedelta
import uuid
from sqlalchemy import select
from api.services.models import WorkoutPlanExercise, WorkoutPlan, WorkoutSession, UserCalendarDay
from tests.integration.test_plan_replacement_api import _seed_preview

async def test_slot_clone_full_quota_metadata_and_replay(client, db, test_user):
    plan, routine, dates, _, _ = await _seed_preview(db, test_user.id)
    slot = await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id == plan.id))
    assert slot.progression_scheme is None
    slot.progression_scheme = 'double'
    slot.target_sets = 4
    plan.gym_snapshot = {'name': 'Preserved gym'}
    extra = WorkoutPlanExercise(plan_id=plan.id, exercise_id=slot.exercise_id, order_index=1,
        target_sets=2, override_reps='12-15', load_mode='stack', setup_id=uuid.uuid4(), load_snapshot={'keep': 1})
    db.add(extra)
    day = await db.scalar(select(UserCalendarDay).where(UserCalendarDay.plan_id==plan.id, UserCalendarDay.target_date==dates[0]))
    created = WorkoutSession(app_user_id=test_user.id, source='plan', status='finished', plan_id=plan.id, calendar_day_id=day.id)
    db.add(created)
    await db.commit()
    payload = dict(plan_id=plan.id, source_plan_exercise_id=slot.id, candidate_id=routine.exercises[0].exercise_id,
        full_slot=dict(target_sets=4), expected_revision=0, operation_id=str(uuid.uuid4()))
    response=await client.post('/exercises/replacements/plan-slot',json=payload)
    assert response.status_code==200, response.text
    result=response.json()
    assert result['affected_dates']==[dates[1].isoformat()]
    assert (await client.post('/exercises/replacements/plan-slot',json=payload)).json()==result
    assert (await client.post('/exercises/replacements/plan-slot',json={**payload,'candidate_id':slot.exercise_id})).status_code==409
    await db.refresh(day); await db.refresh(created); await db.refresh(slot)
    assert day.plan_id==created.plan_id==plan.id and slot.exercise_id==extra.exercise_id
    clone=await db.get(WorkoutPlan,result['new_plan_id'])
    assert clone.revision==1 and clone.gym_snapshot==plan.gym_snapshot
    slots=list((await db.scalars(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==clone.id).order_by(WorkoutPlanExercise.order_index))).all())
    assert (slots[0].target_sets,slots[0].override_reps,slots[0].override_rir)==(4,'6-8',3)
    assert slots[0].progression_scheme == 'double'
    assert slots[0].load_snapshot is None and slots[0].tracking_prescription is None
    for column in WorkoutPlanExercise.__table__.columns:
        if column.name not in ('id','plan_id'):
            assert getattr(slots[1],column.name)==getattr(extra,column.name)
    read=await client.get(f'/plans/{clone.id}')
    assert read.json()['revision']==1 and read.json()['exercises'][0]['id']==slots[0].id

async def test_slot_no_dates_stale_revision_and_exact_provenance(client, db, test_user):
    plan,routine,dates,_,_=await _seed_preview(db,test_user.id,include_locked_days=False)
    rows=list((await db.scalars(select(UserCalendarDay).where(UserCalendarDay.plan_id==plan.id))).all())
    for row in rows: row.target_date=date.today()-timedelta(days=10+row.id)
    slot=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==plan.id))
    await db.commit()
    payload=dict(plan_id=plan.id,source_plan_exercise_id=slot.id,candidate_id=routine.exercises[0].exercise_id,
        full_slot=dict(target_sets=3),expected_revision=1,operation_id=str(uuid.uuid4()))
    assert (await client.post('/exercises/replacements/plan-slot',json=payload)).status_code==409
    payload['expected_revision']=0
    assert (await client.post('/exercises/replacements/plan-slot',json={**payload,'source_plan_exercise_id':99999999})).status_code==404
    assert (await client.post('/exercises/replacements/plan-slot',json={**payload,'full_slot':{'target_sets':2}})).status_code==409
    response=await client.post('/exercises/replacements/plan-slot',json=payload)
    assert response.status_code==200,response.text
    assert response.json()['affected_dates']==[]
    new_id=response.json()['new_plan_id']
    started=await client.post(f'/plans/{new_id}/apply',json=dict(apply_mode='today',target_date=date.today().isoformat(),day_tag='push',micro_tag='medium'))
    assert started.status_code==200,started.text
    future=await db.scalar(select(WorkoutSessionExercise).where(WorkoutSessionExercise.workout_session_id==started.json()['session_id']))
    assert future.exercise_id==payload['candidate_id'] and future.target_sets==3
    assert future.source_plan_exercise_id != slot.id
    assert (await client.post('/exercises/replacements/plan-slot',json={**payload,'operation_id':str(uuid.uuid4())})).status_code==409


import pytest
from api.services.models import WorkoutSessionExercise, AppUserProfile

@pytest.mark.parametrize('path', ['apply', 'workouts_start'])
@pytest.mark.parametrize('explicit', [None, 'fixed_increment'])
async def test_future_start_consumes_slot_scheme_and_range(client, db, test_user, seeded_plan, path, explicit):
    slot=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==seeded_plan.id))
    slot.progression_scheme='double'
    slot.override_reps='6-8'
    slot.override_rir=3
    if explicit:
        profile=await db.scalar(select(AppUserProfile).where(AppUserProfile.app_user_id==test_user.id))
        if profile is None:
            profile=AppUserProfile(app_user_id=test_user.id)
            db.add(profile)
        profile.settings={'progression':{'overrides':{str(slot.exercise_id):explicit}}}
    await db.commit()
    if path=='apply':
        response=await client.post(f'/plans/{seeded_plan.id}/apply',json=dict(apply_mode='today',target_date=date.today().isoformat(),day_tag='push',micro_tag='medium'))
        sid=response.json().get('session_id')
    else:
        response=await client.post('/workouts/start',json=dict(source='free',plan_id=seeded_plan.id))
        sid=response.json().get('id')
    assert response.status_code==200,response.text
    row=await db.scalar(select(WorkoutSessionExercise).where(WorkoutSessionExercise.workout_session_id==sid))
    assert row.prescription['scheme']==(explicit or 'double')
    assert row.recommended_rep_min==6 and row.recommended_rep_max==(6 if explicit else 8) and row.recommended_rir==3

@pytest.mark.parametrize('source_metric', ['reps', 'seconds'])
async def test_metric_plan_only_preserves_compatible_configuration(client, db, test_user, source_metric):
    from api.services.models import Exercise
    plan,routine,_,_,_=await _seed_preview(db,test_user.id,include_locked_days=False)
    slot=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==plan.id))
    source=await db.get(Exercise,slot.exercise_id)
    candidate=await db.get(Exercise,routine.exercises[0].exercise_id)
    profile=dict(schema_version=1,metric='seconds',load_family='bodyweight',allowed_modes=['bodyweight'],
        weight_basis='body_components',execution_kind='static',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    candidate.tracking_profile=profile
    if source_metric=='seconds': source.tracking_profile=profile
    slot.progression_scheme='double'
    slot.tracking_prescription={'range':{'minimum':20,'maximum':40,'increment':5},
        'retained_targets':{'1':{'assignment_id':str(uuid.uuid4()),'metric':'seconds','value':25,'load':{'mode':'bodyweight'},'target_rir':3}}}
    await db.commit()
    payload=dict(plan_id=plan.id,source_plan_exercise_id=slot.id,candidate_id=candidate.id,
        full_slot=dict(target_sets=3,inherited_scheme='double'),expected_revision=0,operation_id=str(uuid.uuid4()))
    response=await client.post('/exercises/replacements/plan-slot',json=payload)
    assert response.status_code==200,response.text
    cloned=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==response.json()['new_plan_id']))
    assert cloned.progression_scheme is None
    assert cloned.target_sets==3
    assert cloned.tracking_prescription==({'range':{'minimum':20,'maximum':40,'increment':5}} if source_metric=='seconds' else None)
    assert cloned.override_rir==(3 if source_metric=='seconds' else None)
    assert slot.tracking_prescription.get('retained_targets')

async def test_foreign_plan_and_runtime_fields_rejected(client, db, test_user):
    from api.services.models import AppUser
    plan,routine,_,_,_=await _seed_preview(db,test_user.id)
    slot=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==plan.id))
    other=AppUser(firebase_uid=str(uuid.uuid4()),email=f'{uuid.uuid4()}@example.com',display_name='Other')
    db.add(other)
    await db.flush()
    plan.app_user_id=other.id
    await db.commit()
    payload=dict(plan_id=plan.id,source_plan_exercise_id=slot.id,candidate_id=routine.exercises[0].exercise_id,
        full_slot=dict(target_sets=3),expected_revision=0,operation_id=str(uuid.uuid4()))
    assert (await client.post('/exercises/replacements/plan-slot',json=payload)).status_code==404
    assert (await client.post('/exercises/replacements/plan-slot',json={**payload,'full_slot':{'target_sets':3,'weight':100,'readiness':{}}})).status_code==422
