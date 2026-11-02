from datetime import datetime, timezone
from uuid import uuid4
import pytest
from sqlalchemy import event
from app.database import engine
from api.services.models import Exercise, WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet

@pytest.mark.asyncio
async def test_preview_preserves_active_slot_readonly_and_rejects_stale_context(client,db,fresh_exercise,test_user):
    fresh_exercise.main_muscle_group='Грудь'
    candidate=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Грудь',equipment_needed=[])
    db.add(candidate)
    workout=WorkoutSession(app_user_id=test_user.id,client_uuid=str(uuid4()),source='free',status='active',started_at=datetime.now(timezone.utc))
    db.add(workout);await db.flush()
    row=WorkoutSessionExercise(workout_session_id=workout.id,client_uuid=str(uuid4()),exercise_id=fresh_exercise.id,order_index=0,target_sets=4,recommended_weight=80,recommended_rep_min=6,recommended_rep_max=8,recommended_rir=0)
    db.add(row);await db.flush()
    for ordinal in (1,2):
        db.add(WorkoutSessionSet(workout_session_exercise_id=row.id,client_uuid=str(uuid4()),set_number=ordinal,set_type='normal',weight=80,reps=6,is_completed=True))
    await db.commit()
    body=dict(source_exercise_id=fresh_exercise.id,candidate_exercise_id=candidate.id,context_kind='active_session',draft_gym_profile_id=str(uuid4()),workout_uuid=workout.client_uuid,source_session_exercise_uuid=row.client_uuid)
    statements=[]
    def capture(conn,cursor,statement,parameters,context,executemany): statements.append(statement)
    event.listen(engine.sync_engine,'before_cursor_execute',capture)
    try:
        response=await client.post('/exercises/replacements/preview',json=body)
        assert response.status_code==200,response.text
        data=response.json();assignment=data['assignment']
        assert assignment['target_sets']==2 and assignment['target_rir']==0
        assert assignment['range']==dict(rep_min=6,rep_max=8)
        assert assignment['basis']=='manual_required' and assignment['prescription'] is None
        body.update(context_as_of=data['context']['as_of'],expected_context_fingerprint=data['context_fingerprint'])
        assert (await client.post('/exercises/replacements/preview',json=body)).json()==data
        body['expected_context_fingerprint']='stale'
        assert (await client.post('/exercises/replacements/preview',json=body)).status_code==409
        assert all(s.lstrip().lower().startswith('select') for s in statements)
    finally: event.remove(engine.sync_engine,'before_cursor_execute',capture)

@pytest.mark.asyncio
async def test_manual_preview_can_warn_about_pain_limit_outside_auto_family(client,db,fresh_exercise,test_user):
    from api.services.models import UserObservation
    candidate=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Грудь',equipment_needed=[])
    db.add(candidate)
    workout=WorkoutSession(app_user_id=test_user.id,client_uuid=str(uuid4()),source='free',status='active',started_at=datetime.now(timezone.utc))
    db.add(workout);await db.flush()
    row=WorkoutSessionExercise(workout_session_id=workout.id,client_uuid=str(uuid4()),exercise_id=fresh_exercise.id,order_index=0,target_sets=4,recommended_rep_min=6,recommended_rep_max=8,recommended_rir=0)
    db.add(row)
    db.add(UserObservation(app_user_id=test_user.id,client_uuid=str(uuid4()),kind='pain',subject='chest',value=2,source='checkin',observed_at=datetime.now(timezone.utc)))
    await db.commit()
    body=dict(source_exercise_id=fresh_exercise.id,candidate_exercise_id=candidate.id,context_kind='active_session',workout_uuid=workout.client_uuid,source_session_exercise_uuid=row.client_uuid,selection_source='manual')
    response=await client.post('/exercises/replacements/preview',json=body)
    assert response.status_code==200,response.text
    assert response.json()['candidate']['pain']=='limit'
    assert 'pain_limit' in response.json()['candidate']['reason_codes']
    assert response.json()['selection_source']=='manual'

@pytest.mark.asyncio
@pytest.mark.parametrize('already_trimmed',[False,True])
async def test_exact_linked_checkin_applies_volume_once(client,db,fresh_exercise,test_user,already_trimmed):
    from api.services.models import UserObservation
    fresh_exercise.main_muscle_group='Грудь'
    candidate=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Грудь',equipment_needed=[])
    db.add(candidate);await db.flush()
    now=datetime.now(timezone.utc)
    past=WorkoutSession(app_user_id=test_user.id,source='free',status='finished',started_at=now,finished_at=now)
    db.add(past);await db.flush()
    history=WorkoutSessionExercise(workout_session_id=past.id,exercise_id=candidate.id,order_index=0)
    db.add(history);await db.flush()
    db.add(WorkoutSessionSet(workout_session_exercise_id=history.id,set_number=1,set_type='normal',weight=40,reps=8,is_completed=True))
    linked=str(uuid4())
    for kind,value in [('sleep',1),('stress',5)]:
        db.add(UserObservation(app_user_id=test_user.id,client_uuid=linked,kind=kind,value=value,source='checkin',observed_at=now))
    await db.commit()
    slot=dict(planned_sets=4,remaining_sets=4,metric='reps',range={'rep_min':6,'rep_max':8},target_rir=0,volume_adapted=already_trimmed)
    body=dict(source_exercise_id=fresh_exercise.id,candidate_exercise_id=candidate.id,context_kind='generator_draft',draft_slot=slot,readiness_checkin_uuid=linked)
    response=await client.post('/exercises/replacements/preview',json=body)
    assert response.status_code==200,response.text
    data=response.json();assert data['assignment']['target_sets']==(4 if already_trimmed else 2)
    assert data['context']['readiness']['level']=='limit'
    body.update(context_as_of=data['context']['as_of'],expected_context_fingerprint=data['context_fingerprint'])
    assert (await client.post('/exercises/replacements/preview',json=body)).json()==data
@pytest.mark.asyncio
async def test_preview_accepted_structure_api_uses_owned_classic_history_and_rejects_invalid_override(client,db,fresh_exercise,test_user):
    fresh_exercise.main_muscle_group='Грудь'
    candidate=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Грудь',equipment_needed=[])
    db.add(candidate);await db.flush()
    now=datetime.now(timezone.utc)
    past=WorkoutSession(app_user_id=test_user.id,source='free',status='finished',started_at=now,finished_at=now)
    db.add(past);await db.flush()
    history=WorkoutSessionExercise(workout_session_id=past.id,exercise_id=candidate.id,order_index=0)
    db.add(history);await db.flush()
    db.add(WorkoutSessionSet(workout_session_exercise_id=history.id,set_number=1,set_type='normal',weight=40,reps=8,is_completed=True))
    await db.commit()
    slot=dict(planned_sets=4,remaining_sets=2,metric='seconds',range={'minimum':20,'maximum':None,'increment':5},target_rir=2)
    structure=dict(metric='reps',range={'minimum':6,'maximum':8,'increment':1},target_rir=0)
    body=dict(source_exercise_id=fresh_exercise.id,candidate_exercise_id=candidate.id,context_kind='generator_draft',draft_slot=slot,accepted_structure=structure)
    response=await client.post('/exercises/replacements/preview',json=body)
    assert response.status_code==200,response.text
    data=response.json()
    assert data['context']['slot']['metric']=='seconds' and data['assignment']['target_sets']==2
    assert data['assignment']['range']==structure['range'] and data['assignment']['target_rir']==0
    assert data['assignment']['basis']=='own_history'
    body.update(context_as_of=data['context']['as_of'],expected_context_fingerprint=data['context_fingerprint'])
    assert (await client.post('/exercises/replacements/preview',json=body)).json()==data
    body.pop('expected_context_fingerprint')
    for patch in [dict(metric='seconds'),dict(target_rir=5),dict(target_sets=99),dict(range={'minimum':10,'maximum':5,'increment':1}),dict(range={'minimum':6.5,'maximum':8.5,'increment':1}),dict(range={'minimum':6,'maximum':8,'increment':0.5})]:
        invalid={**body,'accepted_structure':{**structure,**patch}}
        assert (await client.post('/exercises/replacements/preview',json=invalid)).status_code==422

    open_body={**body,'accepted_structure':{**structure,'range':{'minimum':6,'maximum':None,'increment':1}}}
    opened=await client.post('/exercises/replacements/preview',json=open_body)
    assert opened.status_code==200,opened.text
    assert opened.json()['assignment']['range']==open_body['accepted_structure']['range']

@pytest.mark.asyncio
async def test_selected_draft_gym_scopes_preview_and_rejects_foreign(client,db,fresh_exercise,test_user):
    from api.services.models import GymProfile, AppUser
    fresh_exercise.main_muscle_group='Грудь'
    candidate=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group='Грудь',equipment_needed=['dumbbell'])
    gyms=[GymProfile(app_user_id=test_user.id,name=uuid4().hex,equipment=['dumbbell']),GymProfile(app_user_id=test_user.id,name=uuid4().hex,equipment=['barbell'])]
    foreign_user=AppUser(firebase_uid=str(uuid4()),email=f'{uuid4()}@example.invalid')
    db.add_all([candidate,*gyms,foreign_user]);await db.flush()
    foreign=GymProfile(app_user_id=foreign_user.id,name=uuid4().hex,equipment=['dumbbell']);db.add(foreign);await db.commit()
    band_id=str(uuid4())
    band=await client.put(f'/bands/sets/{band_id}',json={'id':band_id,'name':'Selected gym bands','ownership':'gym','gym_id':str(gyms[0].id),'expected_revision':0,'bands':[{'id':str(uuid4()),'label':'light','position':0}]})
    assert band.status_code==200,band.text
    from api.services.exercise_tracking.replacements import replacement_environment
    for index,gym in enumerate(gyms):
        environment=await replacement_environment(db,test_user.id,draft_gym_profile_id=str(gym.id))
        assert [str(b.id) for b in environment[4]]==([band_id] if index==0 else [])
    slot=dict(planned_sets=4,remaining_sets=4,metric='reps',range={'rep_min':6,'rep_max':8},target_rir=0)
    body=dict(source_exercise_id=fresh_exercise.id,candidate_exercise_id=candidate.id,context_kind='generator_draft',draft_slot=slot)
    contexts=[]
    for index,gym in enumerate(gyms):
        request={**body,'draft_gym_profile_id':str(gym.id)}
        alternatives=await client.post('/exercises/replacements/alternatives',json=request)
        assert alternatives.status_code==200,alternatives.text
        data=alternatives.json();contexts.append(data['context'])
        assert (candidate.id in [c['exercise_id'] for c in data['candidates']]) == (index==0)
        assert data['context']['assignment_environment']['gym_profile_id']==str(gym.id)
        for selection in ('recommended','manual'):
            preview=await client.post('/exercises/replacements/preview',json={**request,'selection_source':selection})
            assert preview.status_code==(200 if index==0 else 409),preview.text
            if index==0:assert preview.json()['context']['inventory_revision']==data['context']['inventory_revision']
    assert contexts[0]['inventory_revision']!=contexts[1]['inventory_revision']
    for gym_id in (foreign.id,uuid4()):
        response=await client.post('/exercises/replacements/preview',json={**body,'draft_gym_profile_id':str(gym_id),'selection_source':'manual'})
        assert response.status_code==404,response.text
