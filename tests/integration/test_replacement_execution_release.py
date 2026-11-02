"""Cumulative release regression: replacement preserves execution identity."""
from uuid import uuid4
import pytest
from tests.integration.test_machine_mode_sync import snapshot
from tests.integration.test_replacement_sync import candidate, record


@pytest.mark.asyncio
@pytest.mark.parametrize('completed,extra', [(False,False), (True,False), (True,True)])
async def test_online_contextual_replacement_resets_target_execution_only(client, fresh_exercise, candidate, test_user, completed, extra):
    body = snapshot(fresh_exercise.id)
    source = body['exercises'][0]
    source['target_sets'] = 3
    source['execution_state'] = dict(schema_version=1, exercise_id=fresh_exercise.id,
        slots={'1': dict(state='forecast', set_client_uuid=None, updated_at='2026-11-02T12:00:00Z')})
    if completed:
        source['sets'] = [dict(client_uuid=str(uuid4()), set_number=1, weight=20, reps=8, is_completed=True)]
        if extra:
            source['sets'][0]['shown_target_snapshot'] = {'execution':{'extra':True}}
    initial = await client.post('/sync/workouts', json=body)
    assert initial.status_code == 200, initial.text
    workout = initial.json()['workout']
    request = dict(context_kind='active_session', workout_uuid=body['client_uuid'],
        source_session_exercise_uuid=source['client_uuid'], source_exercise_id=fresh_exercise.id,
        candidate_exercise_id=candidate.id, selection_source='manual')
    preview = await client.post('/exercises/replacements/preview', json=request)
    assert preview.status_code == 200, preview.text
    data = preview.json()
    operation = record(source, candidate.id, test_user.id)['operation']
    operation.update(context_fingerprint=data['context_fingerprint'], expected_workout_version=initial.json()['sync_version'])
    request.update(context_as_of=data['context']['as_of'], operation=operation,
        assignment=data['assignment'], context=data['context'], local_revision='execution-release')
    endpoint = f"/exercises/sessions/{workout['id']}/exercises/{workout['exercises'][0]['id']}/replace"
    result = await client.post(endpoint, json=dict(new_exercise_id=candidate.id, contextual=request))
    assert result.status_code == 200, result.text
    assert result.json()['remaining_sets'] == (2 if completed and not extra else 3)
    replay = await client.post(endpoint, json=dict(new_exercise_id=candidate.id, contextual=request))
    assert replay.json() == result.json()
    saved = (await client.get(f"/workouts/{workout['id']}")).json()['exercises']
    target = next(row for row in saved if row['exercise']['id'] == candidate.id)
    assert target['execution_state'] is None
    if completed:
        retained = next(row for row in saved if row['exercise']['id'] == fresh_exercise.id)
        assert retained['execution_state']['exercise_id'] == fresh_exercise.id
        assert len(retained['sets']) == 1
        if extra:
            assert retained['sets'][0]['shown_target_snapshot']['execution']['extra'] is True
