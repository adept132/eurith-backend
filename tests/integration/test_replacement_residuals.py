"""Actual producer payloads for the two scoped rereview counterexamples."""
import json
import os
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from api.services.models import Exercise, WorkoutPlan, WorkoutPlanExercise
from api.services.replacements.policy import context_fingerprint
from tests.integration.test_replacement_sync import candidate

FIXTURES = Path(__file__).parents[1] / 'fixtures'


def map_hook_snapshot(original, ids, slot_id, plan_id, owner):
    body = deepcopy(original)
    body['plan_id'] = plan_id
    operations = {}

    def map_row(row):
        row['exercise_id'] = ids[row['exercise_id']]
        if row.get('source_plan_exercise_id') is not None:
            row['source_plan_exercise_id'] = slot_id
        if row.get('replacement_context'):
            row['replacement_context'] = deepcopy(operations[row['replacement_context']['operation_id']])
        for field in ('prescription', 'live_prescription'):
            if row.get(field) and row[field].get('basis', {}).get('exercise_id') in ids:
                row[field]['basis']['exercise_id'] = ids[row[field]['basis']['exercise_id']]

    for record in body['replacement_operations']:
        assert context_fingerprint(record['context']) == record['operation']['context_fingerprint']
        map_row(record['source'])
        ctx = record['context']
        ctx.update(owner_scope=f'local:{owner}', source_exercise_id=ids[ctx['source_exercise_id']])
        ctx['slot']['source_plan_exercise_id'] = slot_id
        record['operation'].update(target_exercise_id=ids[record['operation']['target_exercise_id']], source_plan_exercise_id=slot_id)
        assignment = record['assignment']
        assignment['exercise_id'] = ids[assignment['exercise_id']]
        assignment['prescription']['basis']['exercise_id'] = assignment['exercise_id']
        assignment['context_fingerprint'] = record['operation']['context_fingerprint'] = context_fingerprint(ctx)
        record['request_payload'] = json.dumps({key: record[key] for key in ('operation', 'assignment', 'context', 'local_revision', 'selection_source')})
        operations[record['operation']['operation_id']] = record['operation']
    for row in body['exercises']:
        map_row(row)
    return body


@pytest.mark.asyncio
async def test_actual_split_inplace_hook_chain_server_read_and_replay(client, db, test_user, fresh_exercise, candidate, monkeypatch):
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', 'true')
    third = Exercise(app_user_id=test_user.id, source='custom', name=uuid4().hex, category='isolation', difficulty='beginner', main_muscle_group='Chest', equipment_needed=[])
    plan = WorkoutPlan(app_user_id=test_user.id, name='Residual chain', day_tag='push', micro_tag='adaptive', meso_tag='adaptive')
    db.add_all([third, plan]); await db.flush()
    slot = WorkoutPlanExercise(plan_id=plan.id, exercise_id=fresh_exercise.id, order_index=0, target_sets=4)
    db.add(slot); await db.flush()
    ids = {1: fresh_exercise.id, 2: candidate.id, 3: third.id}
    fixture = json.loads((FIXTURES / 'residual_chain.json').read_text())
    bodies = {stage: map_hook_snapshot(body, ids, slot.id, plan.id, test_user.firebase_uid) for stage, body in fixture.items()}
    await db.commit()
    reads = {}
    version = None
    for stage in ('before', 'after'):
        body = bodies[stage]
        body['base_version'] = version
        synced = await client.post('/sync/workouts', json=body)
        assert synced.status_code == 200, synced.text
        workout_id = synced.json()['workout']['id']
        body['base_version'] = synced.json()['sync_version']
        replay = await client.post('/sync/workouts', json=body)
        assert replay.status_code == 200, replay.text
        version = replay.json()['sync_version']
        detail = await client.get(f'/workouts/{workout_id}')
        assert detail.status_code == 200, detail.text
        reads[stage] = detail.json()
    if os.environ.get('P116_RESIDUAL_READ_EXPORT'):
        Path(os.environ['P116_RESIDUAL_READ_EXPORT']).write_text(json.dumps(reads, indent=2), encoding='utf8')
    for stage, detail in reads.items():
        source, target = sorted(detail['exercises'], key=lambda row: row['order_index'])
        assert source.get('remaining_transferred') is True
        assert target.get('remaining_transferred') is False
        assert source['target_sets'] == 4 and len(source['sets']) == 2
        assert target['target_sets'] == 2
        assert target['replacement_context']['source_session_exercise_uuid'] == target['client_uuid']
        assert len(target['sets']) == (0 if stage == 'before' else 2)


@pytest.mark.asyncio
async def test_loaded_editor_payload_retries_without_refresh_after_save_and_apply_failure(client, db, fresh_exercise, candidate):
    payload = json.loads((FIXTURES / 'residual_editor_save.json').read_text())
    initial = deepcopy(payload)
    initial['exercises'][0].update(exercise_id=fresh_exercise.id, plan_exercise_id=None)
    created = await client.post('/plans/', json=initial)
    assert created.status_code == 201, created.text
    plan_id = created.json()['plan_id']
    slot = await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id == plan_id))
    slot_id = slot.id
    payload['exercises'][0].update(exercise_id=candidate.id, plan_exercise_id=slot_id)
    await db.commit()
    # Commit succeeded but the client did not receive it: resend identical bytes.
    first = await client.put(f'/plans/{plan_id}', json=payload)
    assert first.status_code == 200, first.text
    second = await client.put(f'/plans/{plan_id}', json=payload)
    assert second.status_code == 200, second.text
    # The real editor also retries the same save when the subsequent apply fails.
    failed_apply = await client.post(f'/plans/{plan_id}/apply', json={'apply_mode': 'invalid'})
    assert failed_apply.status_code == 422
    retry = await client.put(f'/plans/{plan_id}', json=payload)
    assert retry.status_code == 200, retry.text
    rows = (await db.execute(select(WorkoutPlanExercise.id, WorkoutPlanExercise.exercise_id).where(WorkoutPlanExercise.plan_id == plan_id))).all()
    assert rows == [(slot_id, candidate.id)]
    from datetime import date
    applied = await client.post(f'/plans/{plan_id}/apply', json={
        'apply_mode': 'single', 'target_date': date.today().isoformat(), 'day_tag': 'push', 'micro_tag': 'adaptive',
    })
    assert applied.status_code == 200, applied.text
    # Once used, the original immutability protection still applies.
    assert (await client.put(f'/plans/{plan_id}', json=payload)).status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid_identity', ['duplicate', 'foreign'])
async def test_invalid_slot_identity_rejects_atomically(client, db, test_user, fresh_exercise, candidate, invalid_identity):
    initial = json.loads((FIXTURES / 'residual_editor_save.json').read_text())
    initial['exercises'][0].update(exercise_id=fresh_exercise.id, plan_exercise_id=None)
    plan_id = (await client.post('/plans/', json=initial)).json()['plan_id']
    slot_id = await db.scalar(select(WorkoutPlanExercise.id).where(WorkoutPlanExercise.plan_id == plan_id))
    revision = await db.scalar(select(WorkoutPlan.revision).where(WorkoutPlan.id == plan_id))
    foreign = WorkoutPlan(app_user_id=test_user.id, name='Different plan', day_tag='push', micro_tag='adaptive', meso_tag='adaptive')
    db.add(foreign); await db.flush()
    foreign_slot = WorkoutPlanExercise(plan_id=foreign.id, exercise_id=candidate.id, order_index=0, target_sets=2)
    db.add(foreign_slot); await db.flush()
    foreign_id = foreign_slot.id
    await db.commit()
    payload = deepcopy(initial)
    payload['name'] = 'Must not persist'
    payload['exercises'][0]['plan_exercise_id'] = slot_id
    extra = deepcopy(payload['exercises'][0])
    extra.update(exercise_id=candidate.id, target_sets=1, plan_exercise_id=slot_id if invalid_identity == 'duplicate' else foreign_id)
    payload['exercises'].append(extra)
    response = await client.put(f'/plans/{plan_id}', json=payload)
    assert response.status_code == (409 if invalid_identity == 'duplicate' else 404), response.text
    assert (await db.execute(select(WorkoutPlan.name, WorkoutPlan.revision).where(WorkoutPlan.id == plan_id))).one() == (initial['name'], revision)
    assert (await db.execute(select(WorkoutPlanExercise.id, WorkoutPlanExercise.exercise_id).where(WorkoutPlanExercise.plan_id == plan_id))).all() == [(slot_id, fresh_exercise.id)]
