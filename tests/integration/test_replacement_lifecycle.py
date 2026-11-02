from copy import deepcopy
from uuid import uuid4
import pytest
import json
from tests.integration.test_machine_mode_sync import snapshot
from tests.integration.test_replacement_sync import candidate

@pytest.mark.asyncio
@pytest.mark.parametrize('typed',[False,True])
@pytest.mark.parametrize('transport',['rpc','sync'])
async def test_explicit_manual_projection_fresh_rpc_and_replay(client, db, fresh_exercise, candidate, test_user, typed, transport):
    if typed:
        candidate.tracking_profile=dict(schema_version=1,metric='seconds',load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='none',execution_kind='static',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
        await db.commit()
    body=snapshot(fresh_exercise.id)
    body['exercises'][0].update(target_sets=2,recommended_rep_min=6,recommended_rep_max=8,recommended_rir=0)
    if not typed:
        body['exercises'][0]['prescription']=dict(scheme='double',reason_code='manual',volume_delta=-2,sets=[dict(set_number=i,weight_kg=100,rep_min=6,rep_max=8,rir=0) for i in (1,2)])
    initial=await client.post('/sync/workouts',json=body)
    assert initial.status_code==200,initial.text
    saved=initial.json()
    req=dict(context_kind='active_session',workout_uuid=body['client_uuid'],source_session_exercise_uuid='exercise-1',source_exercise_id=fresh_exercise.id,candidate_exercise_id=candidate.id,selection_source='manual')
    if typed:req['accepted_structure']=dict(metric='seconds',range=dict(minimum=30,maximum=None,increment=5),target_rir=0)
    response=await client.post('/exercises/replacements/preview',json=req)
    assert response.status_code==200,response.text
    preview=response.json();assignment=deepcopy(preview['assignment'])
    assert assignment['basis']=='manual_required'
    if typed:
        assignment['prescription']=dict(schema_version=1,scheme='metric_position',rules_version='p1-11-v1',range=assignment['range'],target_rir=0,reason_code='no_basis',sets=[dict(working_ordinal=i+1,reason_code='no_basis',misses=0,target=dict(assignment_id=str(uuid4()),metric='seconds',value=value,load=dict(mode='bodyweight'),target_rir=0)) for i,value in enumerate([35,30])])
    else:
        assignment['prescription']=dict(scheme=assignment['scheme'] or 'double',reason_code='manual',reason_text='',basis=dict(exercise_id=candidate.id),engine_version=1,provisional=False,sets=[dict(set_number=i+1,weight_kg=value,rep_min=6,rep_max=8,rir=0,kind='normal') for i,value in enumerate([12,14])])
    op=dict(operation_id=str(uuid4()),source_session_exercise_uuid='exercise-1',target_exercise_id=candidate.id,assignment_revision=1,expected_workout_version=saved['sync_version'],context_fingerprint=preview['context_fingerprint'],original_target_sets=2)
    request=dict(**req,context_as_of=preview['context']['as_of'],operation=op,assignment=assignment,context=preview['context'],local_revision='acceptance')
    url=f"/exercises/sessions/{saved['workout']['id']}/exercises/{saved['workout']['exercises'][0]['id']}/replace"
    if transport=='sync':
        source=deepcopy(body['exercises'][0])
        data={k:request[k] for k in ('operation','assignment','context','local_revision','selection_source')}
        result=dict(status='replaced',target_session_exercise_uuid=source['client_uuid'],remaining_sets=2,session_applied=True,plan_status='not_requested')
        body.update(base_version=saved['sync_version'],replacement_operations=[dict(**data,source=source,result=result,request_payload=json.dumps(data))])
        body['exercises'][0].update(exercise_id=candidate.id,prescription=assignment['prescription'],replacement_context=op)
        synced=await client.post('/sync/workouts',json=body)
        assert synced.status_code==200,synced.text
        stored=synced.json()['workout']['exercises'][0]['prescription']['sets']
        assert [v['target']['value'] if typed else v['weight_kg'] for v in stored]==([35,30] if typed else [12,14])
        body['base_version']=synced.json()['sync_version']
        assert (await client.post('/sync/workouts',json=body)).status_code==200
        return
    for attack in ('quota','rir','range','position','metadata','load'):
        invalid=deepcopy(request)
        if attack=='quota':invalid['assignment']['target_sets']=3
        elif attack=='rir':invalid['assignment']['target_rir']=3
        elif attack=='range':invalid['assignment']['range']={'minimum':1,'maximum':99,'increment':1}
        elif attack=='position':invalid['assignment']['prescription']['sets'][1]['working_ordinal' if typed else 'set_number']=1
        elif attack=='metadata':
            if typed:invalid['assignment']['prescription']['sets'][0]['misses']=2
            else:invalid['assignment']['prescription']['volume_delta']=-2
        elif typed:invalid['assignment']['prescription']['sets'][0]['target']['load']={'mode':'external_weight','weight_kg':99}
        else:invalid['assignment']['prescription']['sets'][0]['weight_kg']=-1
        rejected=await client.post(url,json=dict(new_exercise_id=candidate.id,contextual=invalid))
        assert rejected.status_code in (409,422),(attack,rejected.text)
    response=await client.post(url,json=dict(new_exercise_id=candidate.id,contextual=request))
    assert response.status_code==200,response.text
    replay=await client.post(url,json=dict(new_exercise_id=candidate.id,contextual=request))
    assert replay.status_code==200 and replay.json()==response.json()
    if not typed:
        from sqlalchemy import select
        from api.services.models import WorkoutSession
        reverse_req={**req,'source_exercise_id':candidate.id,'candidate_exercise_id':fresh_exercise.id}
        reverse=await client.post('/exercises/replacements/preview',json=reverse_req)
        assert reverse.status_code==200,reverse.text
        value=reverse.json()
        assert value['context']['slot']['volume_adapted'] is True
        assert value['assignment']['target_sets']==2
        assert value['assignment']['basis']=='manual_required'
        version=await db.scalar(select(WorkoutSession.sync_version).where(WorkoutSession.id==saved['workout']['id']))
        reverse_assignment=deepcopy(value['assignment'])
        reverse_assignment['prescription']=deepcopy(assignment['prescription'])
        reverse_assignment['prescription']['basis']['exercise_id']=fresh_exercise.id
        reverse_op={**op,'operation_id':str(uuid4()),'assignment_revision':2,'target_exercise_id':fresh_exercise.id,'expected_workout_version':version,'context_fingerprint':value['context_fingerprint']}
        reverse_request={**reverse_req,'context_as_of':value['context']['as_of'],'operation':reverse_op,'assignment':reverse_assignment,'context':value['context'],'local_revision':'second'}
        second=await client.post(url,json=dict(new_exercise_id=fresh_exercise.id,contextual=reverse_request))
        assert second.status_code==200,second.text
        assert second.json()['remaining_sets']==2



def test_already_adapted_current_row_keeps_quota_after_replacement_roundtrip():
    from types import SimpleNamespace
    from api.schemas.sync import SyncExerciseSnapshot
    from api.services.replacements.context import slot_from_row
    row=dict(client_uuid='adapted',exercise_id=1,order_index=0,target_sets=2,sets=[dict(client_uuid='done',set_number=1,is_completed=True,weight=12,reps=6)],prescription=dict(scheme='double',reason_code='manual',volume_delta=-2,sets=[dict(set_number=i,weight_kg=12,rep_min=6,rep_max=8,rir=0) for i in (1,2)]))
    normalized=SyncExerciseSnapshot.model_validate(row).model_dump(mode='json')
    slot=slot_from_row(normalized,SimpleNamespace(tracking_profile=None))
    assert slot['remaining_sets']==1
    assert slot.get('volume_adapted') is True
    normalized['prescription']['volume_delta']=0
    normalized['replacement_context']={'assignment_revision':1,'original_target_sets':4}
    for revision in (1,2):
        normalized['replacement_context']['assignment_revision']=revision
        slot=slot_from_row(SyncExerciseSnapshot.model_validate(normalized).model_dump(mode='json'),SimpleNamespace(tracking_profile=None))
        assert slot['remaining_sets']==1 and slot['planned_sets']==2
        assert slot.get('volume_adapted') is True

def test_manual_projection_preserves_existing_own_position():
    from api.services.replacements.service import admits_manual_projection
    from api.services.progression.metric_types import MetricPrescription
    target=dict(assignment_id=str(uuid4()),metric='seconds',value=35,load=dict(mode='bodyweight'),target_rir=0)
    prescription=MetricPrescription.model_validate(dict(range=dict(minimum=30,maximum=None,increment=5),target_rir=0,reason_code='no_basis',sets=[dict(working_ordinal=1,target=target,misses=0,reason_code='dose_up'),dict(working_ordinal=2,target=None,misses=0,reason_code='no_basis')])).model_dump(mode='json')
    fresh=dict(basis='manual_required',exercise_id=2,scheme='metric_position',target_sets=2,metric='seconds',range=prescription['range'],target_rir=0,prescription=prescription)
    submitted=deepcopy(fresh);submitted['prescription']['sets'][1]['target']={**target,'assignment_id':str(uuid4()),'value':30}
    assert admits_manual_projection(fresh,submitted,dict(allowed_modes=['bodyweight']))
    submitted['prescription']['sets'][0]['target']['value']=40
    assert not admits_manual_projection(fresh,submitted,dict(allowed_modes=['bodyweight']))

@pytest.mark.asyncio
async def test_actual_cold_browser_snapshot_admitted_by_asgi(client, fresh_exercise, candidate, test_user):
    from pathlib import Path
    from api.services.replacements.policy import context_fingerprint
    body=json.loads((Path(__file__).parents[1]/'fixtures/p116_browser_replacement.json').read_text(encoding='utf8'))['snapshot']
    journal=body['replacement_operations'][0]
    wire_fingerprint=context_fingerprint(journal['context'])
    assert wire_fingerprint==journal['operation']['context_fingerprint']
    assert wire_fingerprint==journal['assignment']['context_fingerprint']
    # Only fixture account/catalog identities change at the ASGI boundary.
    journal['context']['owner_scope']=f'local:{test_user.firebase_uid}'
    journal['context']['source_exercise_id']=fresh_exercise.id
    journal['source']['exercise_id']=fresh_exercise.id
    journal['operation']['target_exercise_id']=candidate.id
    journal['assignment']['exercise_id']=candidate.id
    journal['assignment']['prescription']['basis']['exercise_id']=candidate.id
    fp=context_fingerprint(journal['context'])
    journal['operation']['context_fingerprint']=fp
    journal['assignment']['context_fingerprint']=fp
    journal['request_payload']=json.dumps({k:journal[k] for k in ('operation','assignment','context','local_revision','selection_source')})
    row=body['exercises'][0];row['exercise_id']=candidate.id;row['replacement_context']=journal['operation'];row['prescription']=journal['assignment']['prescription']
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==200,response.text
    saved=response.json()['workout']['exercises'][0]
    assert [s['weight_kg'] for s in saved['prescription']['sets']]==[12,14]
    assert saved['client_uuid']==row['client_uuid']
    body['base_version']=response.json()['sync_version']
    assert (await client.post('/sync/workouts',json=body)).status_code==200

@pytest.mark.asyncio
@pytest.mark.parametrize('wrong_uuid',[False,True])
async def test_negative_custom_source_and_target_bind_owned_uuids(client,db,candidate,test_user,wrong_uuid):
    from api.services.models import Exercise
    from tests.integration.test_replacement_sync import record
    target=Exercise(app_user_id=test_user.id,source='custom',client_uuid=str(uuid4()),name=uuid4().hex,category='isolation',difficulty='beginner',main_muscle_group=candidate.main_muscle_group,equipment_needed=[])
    db.add(target);await db.commit()
    body=snapshot(-100001);row=body['exercises'][0];row['target_sets']=3
    journal=record(row,-100002,test_user.id)
    journal['operation']['target_exercise_id']=target.id;journal['assignment']['exercise_id']=target.id
    journal.update(catalog_id_map={'-100001':candidate.id,'-100002':target.id},catalog_uuid_map={'-100001':str(uuid4()) if wrong_uuid else candidate.client_uuid,'-100002':target.client_uuid})
    row.update(exercise_id=target.id,replacement_context=journal['operation'])
    body['replacement_operations']=[journal]
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==(409 if wrong_uuid else 200),response.text
    if not wrong_uuid:
        body['base_version']=response.json()['sync_version']
        assert (await client.post('/sync/workouts',json=body)).status_code==200
