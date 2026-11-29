from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from api.services.models import AnalyticsState, PeriodizationProposal, TrainingBlock

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def review_block(db, test_user, monkeypatch):
    monkeypatch.setenv('P108_ANALYTICS_ENABLED', 'true')
    state = AnalyticsState(app_user_id=test_user.id, rules_version='p1-08-v1', source_revision=3,
                           active_revision=3, active_generation=uuid4(), status='ready')
    block = TrainingBlock(app_user_id=test_user.id, block_index=1, microcycle_length=7,
        start_date=date(2026, 10, 1), planned_end_date=date(2026, 10, 7),
        actual_end_date=date(2026, 10, 7), status='closed', close_reason='manual')
    db.add_all([state, block])
    await db.commit()
    return block, state


async def test_review_contract_is_read_only_and_owner_scoped(client, db, test_user, review_block, p108_seed):
    block, _ = review_block
    seed = await p108_seed()
    foreign = TrainingBlock(app_user_id=seed.active_owner_id, block_index=1, microcycle_length=7,
        start_date=date(2026, 10, 1), planned_end_date=date(2026, 10, 7), status='closed')
    db.add(foreign)
    await db.commit()
    statement = select(func.count()).select_from(PeriodizationProposal).where(
        PeriodizationProposal.app_user_id == test_user.id)
    before = await db.scalar(statement)
    path = f'/progress/analytics/blocks/{block.id}/review'
    response = await client.get(path)
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'private, no-store'
    payload = response.json()
    assert payload['state'] == 'ready' and payload['status'] == 'complete'
    assert payload['data_revision'] == 3 and payload['review_version'] == 'p1-18-v1'
    assert payload['close_reason'] == 'manual' and payload['recommendation'] == 'collect_data'
    assert payload['missed_days'] is None and payload['collect_reason'] == 'calendar'
    assert await db.scalar(statement) == before
    assert (await client.get(path, params={'gym_id': 'unknown'})).status_code == 422
    assert (await client.get(f'/progress/analytics/blocks/{foreign.id}/review')).status_code == 404


async def test_review_open_unknown_end_and_unpublished_states(client, db, review_block, monkeypatch):
    block, state = review_block
    path = f'/progress/analytics/blocks/{block.id}/review'
    block.actual_end_date = None
    await db.commit()
    data = (await client.get(path)).json()
    assert data['status'] == 'unknown_end' and data['recommendation'] is None
    block.status = 'active'
    await db.commit()
    data = (await client.get(path)).json()
    assert data['status'] == 'open' and data['recommendation'] is None
    state.status = 'pending'
    state.source_revision = 4
    await db.commit()
    data = (await client.get(path)).json()
    assert data['state'] == 'rebuilding' and 'recommendation' not in data
    monkeypatch.setenv('P108_ANALYTICS_ENABLED', 'false')
    assert (await client.get(path)).json()['state'] == 'disabled'


async def test_review_drops_result_when_history_changes_during_read(client, db, test_user, review_block, monkeypatch):
    from api.services.analytics import service
    from api.services.analytics.state import mark_dirty
    from app.database import SessionLocal

    block, _ = review_block
    assemble = service.block_review

    async def assemble_then_edit(*args):
        result = await assemble(*args)
        async with SessionLocal() as writer:
            await mark_dirty(writer, test_user.id)
            await writer.commit()
        return result

    monkeypatch.setattr(service, 'block_review', assemble_then_edit)
    response = await client.get(f'/progress/analytics/blocks/{block.id}/review')
    assert response.status_code == 200
    assert response.json()['state'] == 'rebuilding'
    assert 'recommendation' not in response.json()
