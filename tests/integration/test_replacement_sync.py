from copy import deepcopy
from uuid import uuid4
import json
import pytest
from tests.integration.test_machine_mode_sync import snapshot
from api.services.replacements.policy import context_fingerprint

@pytest.fixture
async def candidate(db,test_user,fresh_exercise):
    from api.services.models import Exercise
    row=Exercise(app_user_id=test_user.id,source='custom',client_uuid=str(uuid4()),name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group=fresh_exercise.main_muscle_group,equipment_needed=[])
    db.add(row);await db.commit()
    return row

def record(source, target, owner, revision=1):
    ctx=dict(rules_version='p1-16-v1',owner_scope=f'account:{owner}',source_exercise_id=source['exercise_id'],source_session_exercise_uuid=source['client_uuid'],context_kind='active_session',slot=dict(planned_sets=3,remaining_sets=3,metric='reps',range=None,target_rir=None,inherited_scheme=None,source_plan_exercise_id=None),inventory_revision='',catalog_revision='',observation_revision='',history_revision='',active_facts_revision='',as_of='2020-01-01T00:00:00Z',completeness=[],pain_by_exercise={},fatigued_muscles=[],history_by_exercise={},history_window_days=None,favorite_exercise_ids=[])
    fp=context_fingerprint(ctx)
    op=dict(operation_id=str(uuid4()),source_session_exercise_uuid=source['client_uuid'],target_exercise_id=target,assignment_revision=revision,expected_workout_version=None,context_fingerprint=fp,original_target_sets=3)
    assignment=dict(exercise_id=target,target_sets=3,metric='reps',range=None,target_rir=None,scheme=None,prescription=None,basis='manual_required',completeness=[],context_fingerprint=fp)
    data=dict(operation=op,assignment=assignment,context=ctx,local_revision='local',selection_source='manual')
    return dict(**data,source=deepcopy(source),request_payload=json.dumps(data),result=dict(status='replaced',target_session_exercise_uuid=source['client_uuid'],remaining_sets=3,session_applied=True,plan_status='not_requested'))

@pytest.mark.asyncio
async def test_round_trip_revision_and_replay(client,fresh_exercise,db,test_user):
    from api.services.models import Exercise
    other=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group=fresh_exercise.main_muscle_group,equipment_needed=[])
    db.add(other);await db.commit()
    body=snapshot(fresh_exercise.id)
    row=body['exercises'][0];row['target_sets']=3
    first=record(row,other.id,test_user.id)
    row.update(exercise_id=other.id,replacement_context=first['operation'])
    second=record(row,fresh_exercise.id,test_user.id,2)
    row.update(exercise_id=fresh_exercise.id,replacement_context=second['operation'])
    body['replacement_operations']=[first,second]
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==200,response.text
    saved=response.json()['workout']['exercises'][0]
    assert saved.get('replacement_context')==second['operation']
    body['base_version']=response.json()['sync_version']
    replay=await client.post('/sync/workouts',json=body)
    assert replay.status_code==200,replay.text
    body['base_version']=replay.json()['sync_version']
    body['replacement_operations'][0]['request_payload']='changed'
    assert (await client.post('/sync/workouts',json=body)).status_code==409

@pytest.mark.asyncio
async def test_unproven_revision_rejected(client,fresh_exercise):
    body=snapshot(fresh_exercise.id)
    body['exercises'][0]['replacement_context']={'assignment_revision':1,'operation_id':'forged'}
    assert (await client.post('/sync/workouts',json=body)).status_code in (409,422)

@pytest.mark.asyncio
async def test_online_apply_rechecks_preview(client,fresh_exercise,db,test_user):
    from api.services.models import Exercise
    other=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group=fresh_exercise.main_muscle_group,equipment_needed=[])
    db.add(other);await db.commit()
    body=snapshot(fresh_exercise.id);body['exercises'][0]['target_sets']=3
    first=(await client.post('/sync/workouts',json=body)).json()
    req=dict(context_kind='active_session',workout_uuid=body['client_uuid'],source_session_exercise_uuid='exercise-1',source_exercise_id=fresh_exercise.id,candidate_exercise_id=other.id,selection_source='manual')
    preview=await client.post('/exercises/replacements/preview',json=req)
    assert preview.status_code==200,preview.text
    data=preview.json();op=record(body['exercises'][0],other.id,test_user.id)['operation']
    op.update(context_fingerprint=data['context_fingerprint'],expected_workout_version=first['sync_version'])
    request=dict(**req,context_as_of=data['context']['as_of'],operation=op,assignment=data['assignment'],context=data['context'],local_revision='online')
    wid=first['workout']['id'];eid=first['workout']['exercises'][0]['id']
    response=await client.post(f'/exercises/sessions/{wid}/exercises/{eid}/replace',json={'new_exercise_id':other.id,'contextual':request})
    assert response.status_code==200,response.text
    assert response.json().get('session_applied') is True
    replay=await client.post(f'/exercises/sessions/{wid}/exercises/{eid}/replace',json={'new_exercise_id':other.id,'contextual':request})
    assert replay.status_code==200,replay.text
    assert replay.json()==response.json()

@pytest.mark.asyncio
async def test_delayed_assignment_preserves_manual_target_and_new_facts(client,fresh_exercise,test_user,candidate):
    body=snapshot(fresh_exercise.id);row=body['exercises'][0];row['target_sets']=3
    journal=record(row,candidate.id,test_user.id)
    row.update(exercise_id=candidate.id,replacement_context=journal['operation'],sets=[dict(client_uuid='fact',set_number=1,weight=0,reps=8,is_completed=True)])
    body['replacement_operations']=[journal]
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==200,response.text
    saved=response.json()['workout']['exercises'][0]
    assert saved['exercise']['id']==candidate.id
    assert saved['prescription'] is None
    assert saved['sets'][0]['reps']==8
    body['base_version']=response.json()['sync_version']
    assert (await client.post('/sync/workouts',json=body)).status_code==200

@pytest.mark.asyncio
@pytest.mark.parametrize('attack',['owner','source_row','source_set','slot','payload','duplicate','alias'])
async def test_invalid_evidence_is_rejected(client,fresh_exercise,test_user,candidate,attack):
    body=snapshot(fresh_exercise.id);row=body['exercises'][0];row['target_sets']=3
    journal=record(row,candidate.id,test_user.id)
    row.update(exercise_id=candidate.id,replacement_context=journal['operation'])
    body['replacement_operations']=[journal]
    if attack=='owner':journal['context']['owner_scope']='account:foreign'
    if attack=='source_row':journal['source']['server_id']=99999999
    if attack=='source_set':journal['source']['sets']=[dict(client_uuid='other',server_id=99999999,set_number=1,is_completed=False)]
    if attack=='slot':row['source_plan_exercise_id']=99999999
    if attack=='payload':journal['request_payload']='{}'
    if attack=='duplicate':body['exercises'].append(dict(client_uuid='duplicate',exercise_id=candidate.id,order_index=1))
    if attack=='alias':journal['catalog_id_map']={'-10':candidate.id}
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code in (404,409,422),response.text

@pytest.mark.asyncio
async def test_revision_clears_old_write_once_and_rejects_stale(client,fresh_exercise,test_user,candidate):
    body=snapshot(fresh_exercise.id);row=body['exercises'][0];row['target_sets']=3
    row['prescription']=dict(scheme='linear',reason_code='test',sets=[])
    initial=await client.post('/sync/workouts',json=body)
    assert initial.status_code==200,initial.text
    body['base_version']=initial.json()['sync_version']
    first=record(row,candidate.id,test_user.id)
    first['operation']['expected_workout_version']=body['base_version']
    original=json.loads(first['request_payload']);original['operation']=first['operation'];first['request_payload']=json.dumps(original)
    row.update(exercise_id=candidate.id,replacement_context=first['operation'],prescription=None)
    second=record(row,fresh_exercise.id,test_user.id,2)
    row.update(exercise_id=fresh_exercise.id,replacement_context=second['operation'])
    body['replacement_operations']=[first,second]
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==200,response.text
    assert response.json()['workout']['exercises'][0]['prescription'] is None
    body['base_version']=response.json()['sync_version']
    row.update(exercise_id=candidate.id,replacement_context=first['operation'])
    assert (await client.post('/sync/workouts',json=body)).status_code==409

@pytest.mark.asyncio
async def test_empty_technical_set_allows_validated_reassignment(client,fresh_exercise,test_user,candidate):
    body=snapshot(fresh_exercise.id,sets=[dict(client_uuid='empty',set_number=1,is_completed=False)])
    row=body['exercises'][0];row['target_sets']=3
    initial=await client.post('/sync/workouts',json=body)
    assert initial.status_code==200,initial.text
    journal=record(row,candidate.id,test_user.id)
    row.update(exercise_id=candidate.id,replacement_context=journal['operation'],sets=[])
    body.update(base_version=initial.json()['sync_version'],replacement_operations=[journal])
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==200,response.text
    assert response.json()['workout']['exercises'][0]['sets']==[]

@pytest.mark.asyncio
@pytest.mark.parametrize('tamper',[False,True])
@pytest.mark.parametrize('persisted',[False,True])
async def test_split_keeps_source_facts(client,fresh_exercise,test_user,candidate,tamper,persisted):
    body=snapshot(fresh_exercise.id,sets=[dict(client_uuid='performed',set_number=1,weight=12,reps=8,is_completed=True)])
    source=body['exercises'][0];source['target_sets']=4
    source['sets'].append(dict(client_uuid='child',set_number=2,set_type='drop',parent_client_uuid='performed',weight=8,reps=6,is_completed=True))
    if persisted:
        initial=await client.post('/sync/workouts',json=body)
        assert initial.status_code==200,initial.text
        body['base_version']=initial.json()['sync_version']
    journal=record(source,candidate.id,test_user.id)
    journal['context']['slot']['planned_sets']=4
    fp=context_fingerprint(journal['context']);journal['operation']['context_fingerprint']=fp;journal['assignment']['context_fingerprint']=fp
    journal['result'].update(status='added',target_session_exercise_uuid='new-row')
    original={k:journal[k] for k in ('operation','assignment','context','local_revision','selection_source')}
    journal['request_payload']=json.dumps(original)
    body['exercises'].append(dict(client_uuid='new-row',exercise_id=candidate.id,order_index=1,target_sets=3,replacement_context=journal['operation'],sets=[]))
    body['replacement_operations']=[journal]
    if tamper:source['sets'][0]['reps']=99
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==(409 if tamper else 200),response.text

@pytest.mark.asyncio
async def test_custom_creation_uuid_binds_alias(client,fresh_exercise,test_user,monkeypatch):
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1','1')
    uid=str(uuid4())
    profile=dict(schema_version=1,metric='reps',load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='none',execution_kind='dynamic',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    created=await client.post('/exercises',json=dict(name='Offline '+uid,main_muscle_group='back',client_uuid=uid,tracking_profile=profile))
    assert created.status_code==201,created.text
    target=created.json()['id'];body=snapshot(fresh_exercise.id);row=body['exercises'][0];row['target_sets']=3
    journal=record(row,-100001,test_user.id)
    journal['operation']['target_exercise_id']=target;journal['assignment']['exercise_id']=target
    journal.update(catalog_id_map={'-100001':target},catalog_uuid_map={'-100001':uid})
    row.update(exercise_id=target,replacement_context=journal['operation'])
    body['replacement_operations']=[journal]
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==200,response.text

@pytest.mark.asyncio
async def test_known_version_mismatch_rejected(client,fresh_exercise,test_user,candidate):
    body=snapshot(fresh_exercise.id);row=body['exercises'][0];row['target_sets']=3
    initial=await client.post('/sync/workouts',json=body)
    journal=record(row,candidate.id,test_user.id)
    journal['operation']['expected_workout_version']=999
    original=json.loads(journal['request_payload']);original['operation']=journal['operation'];journal['request_payload']=json.dumps(original)
    row.update(exercise_id=candidate.id,replacement_context=journal['operation'])
    body.update(base_version=initial.json()['sync_version'],replacement_operations=[journal])
    assert (await client.post('/sync/workouts',json=body)).status_code==409

@pytest.mark.asyncio
@pytest.mark.parametrize('own',[True,False])
async def test_first_offline_owner_namespace(client,fresh_exercise,test_user,candidate,own):
    body=snapshot(fresh_exercise.id);row=body['exercises'][0];row['target_sets']=3
    journal=record(row,candidate.id,test_user.id)
    journal['context']['owner_scope']='local:'+(test_user.firebase_uid if own else 'foreign')
    fp=context_fingerprint(journal['context']);journal['operation']['context_fingerprint']=fp;journal['assignment']['context_fingerprint']=fp
    journal['request_payload']=json.dumps({k:journal[k] for k in ('operation','assignment','context','local_revision','selection_source')})
    row.update(exercise_id=candidate.id,replacement_context=journal['operation'])
    body['replacement_operations']=[journal]
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==(200 if own else 409),response.text

@pytest.mark.asyncio
@pytest.mark.parametrize('path',['apply','workouts_start'])
async def test_plan_start_carries_actual_slot(client,db,seeded_plan,path):
    from datetime import date
    from sqlalchemy import select
    from api.services.models import WorkoutPlanExercise
    slot=(await db.scalars(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==seeded_plan.id))).one()
    if path=='apply':
        response=await client.post(f'/plans/{seeded_plan.id}/apply',json=dict(apply_mode='today',target_date=date.today().isoformat(),day_tag='push',micro_tag='medium'))
        assert response.status_code==200,response.text
        wid=response.json()['session_id']
    else:
        response=await client.post('/workouts/start',json=dict(source='free',plan_id=seeded_plan.id))
        assert response.status_code==200,response.text
        wid=response.json()['id']
    detail=(await client.get(f'/workouts/{wid}')).json()
    assert detail['exercises'][0]['source_plan_exercise_id']==slot.id

@pytest.mark.asyncio
async def test_additive_migration_and_legacy_snapshot(client,db,fresh_exercise):
    from sqlalchemy import text
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    scripts = ScriptDirectory.from_config(Config('alembic.ini'))
    head = scripts.get_current_head()
    assert '20261102_01' in {revision.revision for revision in scripts.walk_revisions(base='base', head=head)}
    assert await db.scalar(text('select version_num from alembic_version')) == head
    assert await db.scalar(text("select is_nullable from information_schema.columns where table_name='workout_plan_exercises' and column_name='progression_scheme'")) == 'YES'
    assert await db.scalar(text("select is_nullable from information_schema.columns where table_name='workout_plans' and column_name='future_replacement_plan_id'")) == 'YES'
    columns=(await db.execute(text("select column_name,is_nullable from information_schema.columns where table_name in ('workout_sessions','workout_session_exercises') and column_name in ('replacement_operations','replacement_context','source_plan_exercise_id')"))).all()
    assert len(columns)==3 and all(nullable=='YES' for _,nullable in columns)
    response=await client.post('/sync/workouts',json=snapshot(fresh_exercise.id))
    assert response.status_code==200,response.text
    row=response.json()['workout']['exercises'][0]
    assert row['replacement_context'] is None and row['source_plan_exercise_id'] is None

@pytest.mark.asyncio
async def test_offline_prescription_uses_existing_typed_defaults(client,fresh_exercise,test_user,candidate):
    body=snapshot(fresh_exercise.id);row=body['exercises'][0];row['target_sets']=3
    journal=record(row,candidate.id,test_user.id)
    prescription=dict(scheme='linear',reason_code='own_history',sets=[dict(set_number=i,weight_kg=25,rep_min=8,rep_max=12,rir=0) for i in range(1,4)],basis={'exercise_id':candidate.id})
    journal['assignment'].update(prescription=prescription,basis='own_history')
    journal['request_payload']=json.dumps({k:journal[k] for k in ('operation','assignment','context','local_revision','selection_source')})
    row.update(exercise_id=candidate.id,replacement_context=journal['operation'],prescription=prescription)
    body['replacement_operations']=[journal]
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==200,response.text
    assert response.json()['workout']['exercises'][0]['prescription']['sets'][0]['weight_kg']==25

@pytest.mark.asyncio
async def test_journal_cannot_acknowledge_a_discarded_assignment(client,fresh_exercise,test_user,candidate):
    body=snapshot(fresh_exercise.id);row=body['exercises'][0];row['target_sets']=3
    body['replacement_operations']=[record(row,candidate.id,test_user.id)]
    assert (await client.post('/sync/workouts',json=body)).status_code==409

@pytest.mark.asyncio
@pytest.mark.parametrize('facts,delete_source',[(False,False),(True,False),(True,True)])
async def test_deleted_offline_replacement_is_acknowledged_without_resurrection(client,db,fresh_exercise,test_user,candidate,facts,delete_source):
    from api.services.models import WorkoutSession
    body=snapshot(fresh_exercise.id);source=body['exercises'][0];source['target_sets']=4 if facts else 3
    if facts:source['sets']=[dict(client_uuid='source-fact',set_number=1,weight=20,reps=8,is_completed=True)]
    journal=record(source,candidate.id,test_user.id)
    if facts:
        journal['context']['slot']['planned_sets']=4
        fp=context_fingerprint(journal['context']);journal['operation']['context_fingerprint']=fp;journal['assignment']['context_fingerprint']=fp
        journal['result'].update(status='added',target_session_exercise_uuid='new-row')
        journal['request_payload']=json.dumps({k:journal[k] for k in ('operation','assignment','context','local_revision','selection_source')})
    target_uuid=journal['result']['target_session_exercise_uuid']
    tombstone=dict(client_uuid=target_uuid,exercise_id=1,order_index=0,deleted=True,sets=[])
    body['exercises']=([source] if facts else [])+[tombstone]
    if delete_source:source.update(deleted=True)
    body['replacement_operations']=[journal]
    first=await client.post('/sync/workouts',json=body)
    assert first.status_code==200,first.text
    expected=1 if facts and not delete_source else 0
    assert len(first.json()['workout']['exercises'])==expected
    if expected:assert first.json()['workout']['exercises'][0]['sets'][0]['reps']==8
    saved=await db.get(WorkoutSession,first.json()['workout']['id'])
    assert journal['operation']['operation_id'] in saved.replacement_operations
    # Identical retry and retry after acknowledgement clears local deletion intent.
    second=await client.post('/sync/workouts',json=body)
    assert second.status_code==200,second.text
    body['base_version']=second.json()['sync_version']
    body['exercises']=[e for e in body['exercises'] if not e.get('deleted')]
    third=await client.post('/sync/workouts',json=body)
    assert third.status_code==200,third.text
    assert len(third.json()['workout']['exercises'])==expected
    # A stale row cannot resurrect the authoritative deleted UUID.
    body['base_version']=third.json()['sync_version']
    body['exercises'].append(dict(client_uuid=target_uuid,exercise_id=candidate.id,order_index=1,target_sets=3,replacement_context=journal['operation']))
    fourth=await client.post('/sync/workouts',json=body)
    assert fourth.status_code==200,fourth.text
    assert len(fourth.json()['workout']['exercises'])==expected
    body['base_version']=fourth.json()['sync_version']
    body['exercises'][-1].update(deleted=True,server_id=99999999)
    assert (await client.post('/sync/workouts',json=body)).status_code==404

@pytest.mark.asyncio
@pytest.mark.parametrize('foreign_alias',[False,True])
async def test_missing_target_requires_its_own_deletion_intent(client,fresh_exercise,test_user,candidate,foreign_alias):
    body=snapshot(fresh_exercise.id);source=body['exercises'][0];source['target_sets']=3
    journal=record(source,candidate.id,test_user.id)
    tombstone=dict(client_uuid=source['client_uuid'] if foreign_alias else 'unrelated',exercise_id=1,order_index=0,deleted=True)
    if foreign_alias:tombstone['server_id']=99999999
    body.update(exercises=[tombstone],replacement_operations=[journal])
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code in (404,409),response.text

@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['known','known_chain','unique_legacy','wrong_target','wrong_source','ambiguous_legacy','ambiguous_null'])
async def test_contextual_plan_slot_is_exact_source_provenance(client,db,fresh_exercise,test_user,candidate,mode):
    from api.services.models import WorkoutPlan,WorkoutPlanExercise
    plan=WorkoutPlan(app_user_id=test_user.id,name='Slots',day_tag='push',micro_tag='adaptive',meso_tag='adaptive')
    db.add(plan);await db.flush()
    p=WorkoutPlanExercise(plan_id=plan.id,exercise_id=fresh_exercise.id,order_index=0,target_sets=4)
    q=WorkoutPlanExercise(plan_id=plan.id,exercise_id=fresh_exercise.id if mode in ('ambiguous_legacy','ambiguous_null') else candidate.id,order_index=1,target_sets=4)
    db.add_all([p,q]);await db.commit()
    body=snapshot(fresh_exercise.id,plan_id=plan.id,sets=[dict(client_uuid='source-fact',set_number=1,weight=20,reps=8,is_completed=True)])
    source=body['exercises'][0];source['target_sets']=4
    if mode not in ('unique_legacy','ambiguous_legacy','ambiguous_null'):source['source_plan_exercise_id']=p.id
    initial=await client.post('/sync/workouts',json=body)
    assert initial.status_code==200,initial.text
    body['base_version']=initial.json()['sync_version']
    evidence=deepcopy(source);evidence['source_plan_exercise_id']=q.id if mode=='wrong_source' else None if mode=='ambiguous_null' else p.id
    journal=record(evidence,candidate.id,test_user.id)
    journal['operation']['source_plan_exercise_id']=evidence['source_plan_exercise_id']
    journal['context']['slot'].update(planned_sets=4,source_plan_exercise_id=evidence['source_plan_exercise_id'])
    fp=context_fingerprint(journal['context']);journal['operation']['context_fingerprint']=fp;journal['assignment']['context_fingerprint']=fp
    journal['request_payload']=json.dumps({k:journal[k] for k in ('operation','assignment','context','local_revision','selection_source')})
    journal['result'].update(status='added',target_session_exercise_uuid='replacement')
    body['exercises'].append(dict(client_uuid='replacement',exercise_id=candidate.id,order_index=1,target_sets=3,source_plan_exercise_id=q.id if mode=='wrong_target' else evidence['source_plan_exercise_id'],replacement_context=journal['operation']))
    body['replacement_operations']=[journal]
    if mode=='known_chain':
        from api.services.models import Exercise
        third=Exercise(app_user_id=test_user.id,source='custom',name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group=fresh_exercise.main_muscle_group,equipment_needed=[])
        db.add(third);await db.commit()
        target=body['exercises'][-1]
        follow=record(target,third.id,test_user.id,revision=2)
        follow['operation']['source_plan_exercise_id']=p.id
        follow['context']['slot']['source_plan_exercise_id']=p.id
        fp=context_fingerprint(follow['context']);follow['operation']['context_fingerprint']=fp;follow['assignment']['context_fingerprint']=fp
        follow['request_payload']=json.dumps({k:follow[k] for k in ('operation','assignment','context','local_revision','selection_source')})
        target.update(exercise_id=third.id,replacement_context=follow['operation'])
        body['replacement_operations'].append(follow)
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==(200 if mode in ('known','known_chain','unique_legacy','ambiguous_null') else 409),response.text

@pytest.mark.asyncio
async def test_contextual_sync_rejects_actual_foreign_plan_without_slot(client,db,fresh_exercise,test_user,candidate):
    from api.services.models import AppUser,WorkoutPlan
    other=AppUser(firebase_uid='foreign-'+uuid4().hex,email=uuid4().hex+'@example.com');db.add(other);await db.flush()
    plan=WorkoutPlan(app_user_id=other.id,name='Foreign',day_tag='push',micro_tag='adaptive',meso_tag='adaptive');db.add(plan);await db.commit()
    body=snapshot(fresh_exercise.id,plan_id=plan.id);source=body['exercises'][0];source['target_sets']=3
    journal=record(source,candidate.id,test_user.id)
    source.update(exercise_id=candidate.id,replacement_context=journal['operation'])
    body['replacement_operations']=[journal]
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==422,response.text
    assert response.json()['detail']['error']=='invalid_plan_id'
