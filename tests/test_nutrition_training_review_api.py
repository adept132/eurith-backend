from datetime import date, datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import select

from test_nutrition_api import operation, push
from test_nutrition_physical_goal_api import PREFIX, SHARED, STATUS, clients, enroll, error

from api.nutrition.adjustment_models import NutritionAdjustmentDecision
from api.services.models import AppUser, WorkoutSession
from app.database import SessionLocal


REPORT = PREFIX + '/training-review'
CONNECTION = REPORT + '/connection'
MANUAL = PREFIX + '/onboarding/manual-targets'
END = '2026-11-29'
ZONE = 'Europe/Moscow'
TARGETS = {'kcal': '2000', 'protein': '100', 'fat': '60', 'carb': '250'}


async def set_connection(client, headers, enabled, expected_revision):
    response = await client.put(CONNECTION, json={'enabled': enabled, 'expected_revision': expected_revision}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def report(client):
    response = await client.get(REPORT, params={'end_date': END, 'timezone': ZONE})
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'no-store'
    return response.json()


async def targets(client, day, kcal, previous):
    result = await client.put(MANUAL, json={'expected_revision': previous, 'effective_date': day,
                                          'targets': {**TARGETS, 'kcal': kcal}})
    assert result.status_code == 200, result.text


async def meal(client, epoch, day, nutrients, *, complete=True):
    food_payload = {'name': 'QA nutrition', 'nutrients': nutrients}
    food = operation('food', food_payload)
    item = operation('meal', {'diary_date': day, 'occurred_at': day + 'T12:00:00Z', 'timezone': 'UTC',
        'category': 'lunch', 'lines': [{'id': str(uuid4()), 'food_id': food['entity_id'], 'food': food_payload,
                                       'food_revision': 1, 'quantity_g': '100'}]})
    response = await push(client, epoch, food, item)
    assert response.status_code == 200, response.text
    assert [row['status'] for row in response.json()['receipts']] == ['applied', 'applied']
    if complete:
        latest = next(row for row in reversed((await client.get(PREFIX + '/sync/pull')).json()['events'])
                      if row['entity_type'] == 'day' and row['entity_id'] == day)
        result = await client.put(PREFIX + '/diary/days/' + day,
                                  json={'status': 'complete', 'expected_revision': latest['revision']})
        assert result.status_code == 200, result.text


async def owner_id(db, client):
    return await db.scalar(select(AppUser.id).where(AppUser.firebase_uid == client.headers['x-test-uid']))


async def workouts(client, *sessions):
    async with SessionLocal.begin() as db:
        owner = await owner_id(db, client)
        for timestamp, status in sessions:
            started = datetime.fromisoformat(timestamp)
            db.add(WorkoutSession(app_user_id=owner, source='free', status=status, started_at=started,
                                  finished_at=started + timedelta(hours=1) if status == 'finished' else None))


async def test_training_groups_handle_gaps_goals_workout_timezone_and_account_isolation(clients):
    a, b = clients
    headers = await enroll(a, numerical=False)
    await enroll(b, numerical=False)
    assert await set_connection(a, headers, True, 0) == {'enabled': True, 'revision': 1}
    await targets(a, '2026-11-23', '2000', 0)
    await targets(a, '2026-11-27', '2400', 1)
    await targets(a, '2026-12-01', '3000', 2)
    epoch = headers['X-Nutrition-Epoch']
    await meal(a, epoch, '2026-11-23', {**TARGETS, 'kcal': '1800'})
    await meal(a, epoch, '2026-11-24', {**TARGETS, 'fat': None})
    await meal(a, epoch, '2026-11-25', {**TARGETS, 'kcal': '5000'}, complete=False)
    await meal(a, epoch, '2026-11-27', {**TARGETS, 'kcal': '2360', 'fat': '66'})
    await meal(a, epoch, '2026-11-28', {**TARGETS, 'kcal': '2200'})
    await workouts(a, ('2026-11-22T20:00:00Z', 'finished'), ('2026-11-23T21:00:00Z', 'finished'),
                   ('2026-11-24T05:30:00Z', 'finished'), ('2026-11-25T09:30:00Z', 'finished'),
                   ('2026-11-26T09:30:00Z', 'active'), ('2026-11-26T21:15:00Z', 'finished'),
                   ('2026-11-29T21:00:00Z', 'finished'))
    await workouts(b, ('2026-11-28T15:00:00Z', 'finished'))
    before = (await a.get(PREFIX + '/sync/pull')).json(), (await a.get(STATUS)).json()

    result = await report(a)
    assert result['enabled'] and result['revision'] == 1
    week = result['report']
    assert (week['start_date'], week['end_date'], week['timezone']) == ('2026-11-23', END, ZONE)
    assert week['tolerance_percent'] == 10
    training = week['with_workout']
    rest = week['without_recorded_workout']
    assert training['dates'] == ['2026-11-24', '2026-11-25', '2026-11-27']
    assert rest['dates'] == ['2026-11-23', '2026-11-26', '2026-11-28', END]
    assert training['days'] == {'complete': 2, 'partial': 1, 'empty': 0}
    assert rest['days'] == {'complete': 2, 'partial': 0, 'empty': 2}
    assert training['nutrients']['kcal'] == {'average': '2180.000', 'average_days': 2, 'within_range': 2, 'assessed_days': 2}
    assert training['nutrients']['fat'] == {'average': '66.000', 'average_days': 1, 'within_range': 1, 'assessed_days': 1}
    assert rest['nutrients']['kcal'] == {'average': '2000.000', 'average_days': 2, 'within_range': 2, 'assessed_days': 2}
    assert before == ((await a.get(PREFIX + '/sync/pull')).json(), (await a.get(STATUS)).json())
    assert await report(b) == {'enabled': False, 'revision': 0, 'report': None}


async def test_connection_is_explicit_revocable_and_never_queries_workouts_when_disabled(clients, monkeypatch):
    from api.nutrition import training_review

    a, _ = clients
    headers = await enroll(a)
    assert (await a.put(SHARED, json={'title': 'QA Strength', 'expected_revision': 0})).status_code == 200
    assert (await a.put(PREFIX + '/physical-goal/link', json={'linked': True, 'expected_revision': 1}, headers=headers)).status_code == 200
    original = training_review.finished_workout_days

    async def forbidden(*args, **kwargs):
        raise AssertionError('The disconnected report queried workouts')

    monkeypatch.setattr(training_review, 'finished_workout_days', forbidden)
    assert await report(a) == {'enabled': False, 'revision': 0, 'report': None}
    error(await a.put(CONNECTION, json={'enabled': True, 'expected_revision': 0}), 409, 'epoch_mismatch')
    assert await set_connection(a, headers, True, 0) == {'enabled': True, 'revision': 1}
    assert await set_connection(a, headers, True, 1) == {'enabled': True, 'revision': 1}
    monkeypatch.setattr(training_review, 'finished_workout_days', original)
    assert (await report(a))['report'] is not None
    assert await set_connection(a, headers, False, 1) == {'enabled': False, 'revision': 2}
    error(await a.put(CONNECTION, json={'enabled': True, 'expected_revision': 1}, headers=headers),
          409, 'training_review_revision_conflict')
    monkeypatch.setattr(training_review, 'finished_workout_days', forbidden)
    assert await report(a) == {'enabled': False, 'revision': 2, 'report': None}
    assert (await a.get(STATUS)).json()['physical_goal']['linked']


async def test_accepted_daily_budget_precedes_the_goal_and_ignores_obsolete_allocation(clients):
    a, _ = clients
    headers = await enroll(a, numerical=False)
    await set_connection(a, headers, True, 0)
    await targets(a, '2026-11-23', '2000', 0)
    await targets(a, '2026-11-27', '2400', 1)
    epoch = headers['X-Nutrition-Epoch']
    await meal(a, epoch, '2026-11-24', {**TARGETS, 'kcal': '1700'})
    await meal(a, epoch, '2026-11-28', {**TARGETS, 'kcal': '2400'})
    async with SessionLocal.begin() as db:
        owner = await owner_id(db, a)
        db.add(NutritionAdjustmentDecision(app_user_id=owner, epoch=UUID(epoch), proposal_id='b' * 64, kind='weekly',
            scope_date=date(2026, 11, 23), goal_revision=1, accepted=True, decided_at=datetime.now(timezone.utc),
            proposal={'targets': [{**TARGETS, 'date': d, 'kcal': '1800'} for d in ('2026-11-24', '2026-11-28')]},
            evidence={'rules_version': 1}))
    result = (await report(a))['report']['without_recorded_workout']['nutrients']['kcal']
    assert result == {'average': '2050.000', 'average_days': 2, 'within_range': 2, 'assessed_days': 2}


async def test_without_goals_empty_groups_zeros_and_reset(clients):
    a, _ = clients
    headers = await enroll(a, numerical=False)
    await set_connection(a, headers, True, 0)
    epoch = headers['X-Nutrition-Epoch']
    await meal(a, epoch, '2026-11-24', {'kcal': '0', 'protein': '0', 'fat': '0', 'carb': '0'})
    result = (await report(a))['report']
    assert result['without_recorded_workout']['nutrients']['kcal'] == {
        'average': '0.000', 'average_days': 1, 'within_range': 0, 'assessed_days': 0}
    assert result['with_workout']['nutrients']['kcal'] == {
        'average': None, 'average_days': 0, 'within_range': 0, 'assessed_days': 0}
    reset = await a.post(PREFIX + '/data/reset', json={'expected_epoch': epoch, 'operation_id': str(uuid4()), 'confirmed': True})
    assert reset.status_code == 200, reset.text
    new = {'X-Nutrition-Epoch': reset.json()['epoch']}
    assert (await a.put(PREFIX + '/onboarding/diary-only', headers=new)).status_code == 200
    assert await report(a) == {'enabled': False, 'revision': 0, 'report': None}
    error(await a.put(CONNECTION, json={'enabled': True, 'expected_revision': 0}, headers=headers), 409, 'epoch_mismatch')


async def test_training_review_validates_window_and_authentication(clients):
    a, _ = clients
    assert (await a.get(REPORT, headers={'x-test-uid': ''})).status_code == 401
    assert (await a.get(REPORT)).status_code == 403
    headers = await enroll(a)
    assert (await a.get(REPORT, params={'timezone': 'Unknown/Zone'})).status_code == 422
    assert (await a.get(REPORT, params={'end_date': '0001-01-03'})).status_code == 422
    future = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
    assert (await a.get(REPORT, params={'end_date': future})).status_code == 422
    assert (await a.put(CONNECTION, json={'enabled': 1, 'expected_revision': 0}, headers=headers)).status_code == 422
