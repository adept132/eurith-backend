import asyncio
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import os
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select


db_url = os.environ.get('TEST_DATABASE_URL', '')
if not db_url:
    pytest.skip('set TEST_DATABASE_URL to an isolated PostgreSQL test database', allow_module_level=True)
if (urlparse(db_url).hostname not in ('localhost', '127.0.0.1') or not urlparse(db_url).path.endswith('_test')
        or os.environ.get('DATABASE_URL') != db_url):
    raise RuntimeError('Nutrition adjustment tests require a matching localhost *_test PostgreSQL database')

import firebase_admin

if not firebase_admin._apps:
    firebase_admin.initialize_app(options={'projectId': 'demo-eurith-nutrition'})

from api.deps import get_current_firebase_claims
from api.nutrition import adjustment_service
from api.nutrition.adjustment_models import NutritionAdjustmentDecision
from api.nutrition.models import NutritionDay, NutritionEvent, NutritionGoalRevision, NutritionMeal, NutritionMealLine
from api.routers import nutrition, nutrition_adjustments
from api.services.models import AppUser, UserAnthropometry
from app.database import SessionLocal, engine


DAY = timedelta(days=1)
NOW = datetime(2026, 11, 20, 16, tzinfo=timezone.utc)  # Friday
URL = '/nutrition/v1/adjustments'
DECISION = URL + '/decision'


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr(adjustment_service, 'utc_now', lambda: NOW)
    monkeypatch.setenv('NUTRITION_CURSOR_SECRET', 'test-only-cursor-secret-at-least-32-bytes')
    app = FastAPI()
    app.include_router(nutrition.router)
    app.include_router(nutrition_adjustments.router)

    async def claim(request: Request):
        if not (uid := request.headers.get('x-test-uid')):
            raise HTTPException(401)
        return {'uid': uid, 'email': f'{uid}@example.test', 'email_verified': True}

    app.dependency_overrides[get_current_firebase_claims] = claim
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as session:
        yield session
    await engine.dispose()


async def seed(client, *, weights=True):
    uid = uuid4().hex
    headers = {'x-test-uid': uid}
    onboard = '/nutrition/v1/onboarding/'
    assert (await client.get(URL, headers=headers)).status_code == 403
    assert (await client.put(onboard + 'birth-date', headers=headers, json={
        'action': 'enter', 'expected_birth_date_revision': 0, 'birth_date': '1992-02-29',
    })).status_code == 200
    assert (await client.put(onboard + 'diary-only', headers=headers)).status_code == 200
    async with SessionLocal() as db:
        owner = await db.scalar(select(AppUser.id).where(AppUser.firebase_uid == uid))
        db.add(NutritionGoalRevision(
            app_user_id=owner, id=uuid4(), revision=1, effective_date=NOW.date() - 14 * DAY,
            kcal=Decimal(2200), protein=Decimal(150), fat=Decimal(70), carb=Decimal('242.5'), source='guided',
            program={'method': 'mifflin_st_jeor_v1', 'applicability': 'eligible', 'phase': 'loss', 'activity': 'light',
                     'timezone': 'Europe/Moscow', 'weekly_rate_pct': '-0.5', 'safety_floor_kcal': '1650',
                     'estimated_tdee_kcal': '2400'},
        ))
        for offset in range(14, -1, -1):
            day = NOW.date() - offset * DAY
            logged_at = datetime.combine(day, time(12), tzinfo=timezone.utc)
            db.add(NutritionDay(app_user_id=owner, diary_date=day, revision=1, status='complete'))
            meal = NutritionMeal(app_user_id=owner, id=uuid4(), diary_date=day, category='lunch',
                                 timezone='Europe/Moscow', occurred_at=logged_at)
            db.add(meal)
            await db.flush()
            db.add(NutritionMealLine(app_user_id=owner, meal_id=meal.id, id=uuid4(), position=0, quantity_g=Decimal(100),
                                    food_id=uuid4(), food_revision=1,
                                    snapshot={'actual': {'kcal': '2200.000' if offset else '2280.000'}}))
            if weights and offset > 0:
                db.add(UserAnthropometry(app_user_id=owner, measured_at=logged_at, weight=80,
                                         observation_id=uuid4(), explicit_weight=True, source_app='nutrition'))
        await db.commit()
    return headers, owner


async def preview(client, headers):
    result = await client.get(URL, headers=headers)
    assert result.status_code == 200, result.text
    return result.json()


@pytest.mark.asyncio
async def test_adaptive_counts_measurement_days_and_ignores_reception_dates(client, monkeypatch):
    headers, owner = await seed(client, weights=False)
    async with SessionLocal() as db:
        for offset in (14, 13, 12, 11, 7, 6, 5):
            db.add(UserAnthropometry(app_user_id=owner, weight=80, submitted_fields=['weight'],
                                     measured_on=NOW.date() - offset * DAY, recorded_at=NOW))
        db.add(UserAnthropometry(app_user_id=owner, weight=80, explicit_weight=True, observation_id=uuid4(),
                                 recorded_at=NOW - 4 * DAY))
        await db.commit()

    monkeypatch.setattr(adjustment_service, 'utc_now', lambda: NOW - DAY)
    assert (await preview(client, headers))['adaptive']['reason'] == 'wait_for_observation'
    monkeypatch.setattr(adjustment_service, 'utc_now', lambda: NOW)
    assert (await preview(client, headers))['adaptive']['reason'] == 'insufficient_weights'

    async with SessionLocal() as db:
        db.add(UserAnthropometry(app_user_id=owner, weight=80, submitted_fields=['weight'],
                                 measured_on=NOW.date() - 4 * DAY, recorded_at=NOW))
        await db.commit()
    result = (await preview(client, headers))['adaptive']
    assert result['status'] == 'available'
    assert result['proposal']['effective_date'] == (NOW.date() + DAY).isoformat()


def request(kind, value, *, accept=True):
    return {'kind': kind, 'proposal_id': value[kind]['proposal']['id'], 'accept': accept}


@pytest.mark.asyncio
async def test_weekly_replay_no_stack_owner_isolation_and_restore(client, monkeypatch):
    assert (await client.get(URL)).status_code == 401
    headers, owner = await seed(client)
    other, _ = await seed(client, weights=False)
    value = await preview(client, headers)
    assert value['adaptive']['status'] == value['weekly']['status'] == 'available'
    body = request('weekly', value)
    assert (await client.put(DECISION, headers=other, json=body)).json()['detail']['code'] == 'adjustment_stale'
    first, retry = await asyncio.gather(*(client.put(DECISION, headers=headers, json=body) for _ in range(2)))
    assert first.status_code == retry.status_code == 200
    assert first.json() == retry.json()
    result = first.json()
    assert result['weekly']['status'] == 'accepted'
    assert result['adaptive']['reason'] == 'weekly_allocation_active'
    assert result['allocations'] == value['weekly']['proposal']['targets']
    assert result['historical_allocations'] == []
    assert (await client.put(DECISION, headers=headers, json={**body, 'accept': False})).json()['detail']['code'] == (
        'adjustment_already_decided')
    assert (await client.put(DECISION, headers=headers, json=request('adaptive', value))).json()['detail']['code'] == (
        'adjustment_stale')

    pull = await client.get('/nutrition/v1/sync/pull', headers=headers)
    assert len([event for event in pull.json()['events'] if event['entity_type'] == 'adjustment']) == 1
    status = (await client.get('/nutrition/v1/sync/status', headers=headers)).json()
    snapshot = (await client.post('/nutrition/v1/sync/bootstrap', headers=headers, json={
        'epoch': status['epoch'], 'bootstrap_id': str(uuid4()),
    })).json()
    restored = (await client.get('/nutrition/v1/sync/bootstrap/' + snapshot['snapshot_id'], headers=headers,
                                 params={'page_token': snapshot['page_token']})).json()
    assert any(doc['entity_type'] == 'adjustment' and doc['payload']['proposal']['targets'] == result['allocations']
               for doc in restored['documents'])
    async with SessionLocal() as db:
        count = await db.scalar(select(func.count()).select_from(NutritionAdjustmentDecision).where(
            NutritionAdjustmentDecision.app_user_id == owner))
        assert count == 1
    monkeypatch.setattr(adjustment_service, 'utc_now', lambda: NOW + 3 * DAY)
    next_week = await preview(client, headers)
    assert next_week['allocations'] == []
    assert next_week['historical_allocations'] == result['allocations']
    monkeypatch.setattr(adjustment_service, 'utc_now', lambda: NOW + 12 * DAY)
    assert (await preview(client, headers))['historical_allocations'] == []


@pytest.mark.asyncio
async def test_historical_allocation_only_applies_to_its_original_goal_revision(client, monkeypatch):
    headers, _ = await seed(client)
    proposed = await preview(client, headers)
    accepted = await client.put(DECISION, headers=headers, json=request('weekly', proposed))
    assert accepted.status_code == 200
    expected = accepted.json()['allocations']
    revised = await client.put('/nutrition/v1/onboarding/manual-targets', headers=headers, json={
        'expected_revision': 1, 'effective_date': '2026-11-22',
        'targets': {'kcal': '2300', 'protein': '150', 'fat': '70', 'carb': '267.5'},
    })
    assert revised.status_code == 200
    monkeypatch.setattr(adjustment_service, 'utc_now', lambda: NOW + 3 * DAY)
    after = await preview(client, headers)
    assert after['allocations'] == []
    assert after['historical_allocations'] == expected[:1]


@pytest.mark.asyncio
async def test_weight_and_diary_edits_stale_then_adaptive_applies_tomorrow_once(client):
    headers, owner = await seed(client)
    older = await preview(client, headers)
    async with SessionLocal() as db:
        db.add(UserAnthropometry(app_user_id=owner, measured_at=NOW - DAY, weight=80.05, observation_id=uuid4(),
                                 explicit_weight=True, source_app='eurith'))
        await db.commit()
    old = await client.put(DECISION, headers=headers, json=request('adaptive', older))
    assert old.status_code == 409 and old.json()['detail']['code'] == 'adjustment_stale'

    body = request('weekly', await preview(client, headers))
    date_path = f'/nutrition/v1/diary/days/{NOW.date().isoformat()}'
    assert (await client.put(date_path, headers=headers, json={'expected_revision': 1, 'status': 'partial'})).status_code == 200
    edited = await client.put(DECISION, headers=headers, json=body)
    assert edited.status_code == 409 and edited.json()['detail']['code'] == 'adjustment_stale'

    current = await preview(client, headers)
    body = request('adaptive', current)
    saved = await client.put(DECISION, headers=headers, json=body)
    assert saved.status_code == 200 and saved.json()['adaptive']['status'] == 'accepted'
    assert (await client.put(DECISION, headers=headers, json=body)).status_code == 200
    async with SessionLocal() as db:
        goals = list(await db.scalars(select(NutritionGoalRevision).where(NutritionGoalRevision.app_user_id == owner)
                                     .order_by(NutritionGoalRevision.revision)))
        assert len(goals) == 2 and goals[0].kcal == Decimal(2200)
        assert goals[1].effective_date == date(2026, 11, 21) and goals[1].source == 'adapted'
        assert goals[1].protein == goals[0].protein and goals[1].fat == goals[0].fat
        events = list(await db.scalars(select(NutritionEvent).where(NutritionEvent.app_user_id == owner)
                                      .order_by(NutritionEvent.seq.desc(), NutritionEvent.item_index).limit(2)))
        assert [event.document['entity_type'] for event in events] == ['profile', 'adjustment']
        assert events[0].seq == events[1].seq and all(event.transaction_event_count == 2 for event in events)


@pytest.mark.asyncio
async def test_decline_has_no_targets_and_unknown_intake_cannot_be_used(client):
    headers, owner = await seed(client, weights=False)
    async with SessionLocal() as db:
        line = await db.scalar(select(NutritionMealLine).join(NutritionMeal, NutritionMeal.id == NutritionMealLine.meal_id)
                               .where(NutritionMeal.app_user_id == owner, NutritionMeal.diary_date == NOW.date()))
        line.snapshot = {'actual': {'kcal': None}}
        await db.commit()
    value = await preview(client, headers)
    assert value['adaptive']['reason'] == 'insufficient_weights'
    assert value['weekly']['reason'] == 'day_not_complete'
    async with SessionLocal() as db:
        line = await db.scalar(select(NutritionMealLine).join(NutritionMeal, NutritionMeal.id == NutritionMealLine.meal_id)
                               .where(NutritionMeal.app_user_id == owner, NutritionMeal.diary_date == NOW.date()))
        line.snapshot = {'actual': {'kcal': '2280.000'}}
        await db.commit()
    body = request('weekly', await preview(client, headers), accept=False)
    denied = await client.put(DECISION, headers=headers, json=body)
    assert denied.status_code == 200 and denied.json()['weekly']['status'] == 'declined'
    assert denied.json()['allocations'] == []
    assert (await client.put(DECISION, headers=headers, json=body)).json() == denied.json()
