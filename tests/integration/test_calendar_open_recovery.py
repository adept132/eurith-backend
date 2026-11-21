from datetime import timedelta

import pytest
from sqlalchemy import select

from api.services.models import UserCalendarDay
from api.services.periodization.repository import ensure_active_block, get_active_block
from api.services.scheduling_engine import SchedulingEngine, active_calendar_clause
from tests.integration.test_periodization_calendar import _seed, TODAY


@pytest.mark.asyncio
async def test_open_recovers_empty_active_split_and_is_idempotent(test_user, db):
    await _seed(db, test_user.id)
    await SchedulingEngine.ensure_horizon(db, test_user.id, TODAY)
    block = await get_active_block(db, test_user.id)
    rows = list((await db.execute(select(UserCalendarDay).where(UserCalendarDay.app_user_id == test_user.id, active_calendar_clause()))).scalars())
    assert rows and rows[0].target_date == TODAY
    before = {(r.id, r.obligation_uuid, r.target_date) for r in rows}
    await SchedulingEngine.ensure_horizon(db, test_user.id, TODAY)
    after = list((await db.execute(select(UserCalendarDay).where(UserCalendarDay.app_user_id == test_user.id, active_calendar_clause()))).scalars())
    assert {(r.id, r.obligation_uuid, r.target_date) for r in after} == before
    assert (await get_active_block(db, test_user.id)).id == block.id


@pytest.mark.asyncio
async def test_open_repairs_missing_today_and_rolls_expired_block_without_rewriting_history(test_user, db):
    await _seed(db, test_user.id)
    block = await ensure_active_block(db, test_user.id, TODAY)
    await SchedulingEngine.generate_block_days(db, test_user.id, block, TODAY, block.planned_end_date)
    old = list((await db.execute(select(UserCalendarDay).where(UserCalendarDay.app_user_id == test_user.id))).scalars())
    before = {(r.id, r.obligation_uuid, r.target_date) for r in old}
    today = block.planned_end_date + timedelta(days=1)
    await SchedulingEngine.ensure_horizon(db, test_user.id, today)
    successor = await get_active_block(db, test_user.id)
    assert successor.id != block.id and successor.start_date <= today <= successor.planned_end_date
    assert (await db.execute(select(UserCalendarDay).where(UserCalendarDay.app_user_id == test_user.id, UserCalendarDay.target_date == today, active_calendar_clause()))).scalar_one()
    await SchedulingEngine.ensure_horizon(db, test_user.id, today)
    assert (await get_active_block(db, test_user.id)).id == successor.id
    persisted = list((await db.execute(select(UserCalendarDay).where(UserCalendarDay.app_user_id == test_user.id, UserCalendarDay.block_id == block.id))).scalars())
    assert {(r.id, r.obligation_uuid, r.target_date) for r in persisted} == before
@pytest.mark.asyncio
async def test_simultaneous_opens_materialize_each_active_date_once(test_user, db):
    import asyncio
    from sqlalchemy.ext.asyncio import AsyncSession
    await _seed(db, test_user.id)
    await ensure_active_block(db, test_user.id, TODAY)
    class ConcurrentOpenSession(AsyncSession):
        async def flush(self, objects=None):
            if any(isinstance(row, UserCalendarDay) for row in self.new):
                await asyncio.sleep(0.1)  # Let another open finish reading before insertion.
            return await super().flush(objects)
    ready = 0
    both_connected = asyncio.Event()
    async def open_calendar():
        nonlocal ready
        async with ConcurrentOpenSession(bind=db.bind, expire_on_commit=False) as other:
            await other.connection()
            ready += 1
            if ready == 2:
                both_connected.set()
            await both_connected.wait()
            await SchedulingEngine.ensure_horizon(other, test_user.id, TODAY)
    await asyncio.gather(open_calendar(), open_calendar())
    rows = list((await db.execute(select(UserCalendarDay).where(UserCalendarDay.app_user_id == test_user.id, active_calendar_clause()))).scalars())
    assert len(rows) == len({r.target_date for r in rows}) == 14


@pytest.mark.asyncio
async def test_open_recovers_empty_split_without_periodization(test_user, db):
    from datetime import datetime
    from sqlalchemy import delete
    from api.services.models import AppUserMesocycle, AppUserMicrocycle, UserSplit
    await _seed(db, test_user.id)
    await db.execute(delete(AppUserMesocycle).where(AppUserMesocycle.app_user_id == test_user.id))
    await db.execute(delete(AppUserMicrocycle).where(AppUserMicrocycle.app_user_id == test_user.id))
    split = (await db.execute(select(UserSplit).where(UserSplit.app_user_id == test_user.id))).scalar_one()
    split.start_date = datetime.combine(TODAY, datetime.min.time())
    await db.commit()
    await SchedulingEngine.ensure_horizon(db, test_user.id, TODAY)
    rows = list((await db.execute(select(UserCalendarDay).where(UserCalendarDay.app_user_id == test_user.id, active_calendar_clause()))).scalars())
    assert len(rows) == 91
    before = {(r.id, r.obligation_uuid) for r in rows}
    await SchedulingEngine.ensure_horizon(db, test_user.id, TODAY)
    rows = list((await db.execute(select(UserCalendarDay).where(UserCalendarDay.app_user_id == test_user.id, active_calendar_clause()))).scalars())
    assert {(r.id, r.obligation_uuid) for r in rows} == before