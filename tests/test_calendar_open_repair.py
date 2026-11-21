from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.services.scheduling_engine import SchedulingEngine

@pytest.mark.asyncio
@pytest.mark.parametrize('max_date', [None, date(2026, 12, 30)])
async def test_horizon_repairs_active_block_even_without_rows_or_with_old_future_tail(monkeypatch, max_date):
    today = date(2026, 11, 21)
    block = SimpleNamespace(id=22, start_date=today-timedelta(days=3), planned_end_date=today+timedelta(days=10))
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar=lambda: max_date)))
    ensure = AsyncMock(return_value=block)
    generate = AsyncMock(return_value=2)
    finish = AsyncMock()
    monkeypatch.setattr('api.services.periodization.repository.get_active_block', AsyncMock(return_value=block))
    monkeypatch.setattr('api.services.periodization.repository.ensure_active_block', ensure)
    monkeypatch.setattr(SchedulingEngine, 'generate_block_days', generate)
    monkeypatch.setattr('api.services.scheduling_engine._finish_generation', finish)
    await SchedulingEngine.ensure_horizon(db, 7, today)
    ensure.assert_awaited_once_with(db, 7, today, commit=False)
    generate.assert_awaited_once_with(db, 7, block, from_date=today, until_date=block.planned_end_date, commit=False)

@pytest.mark.asyncio
async def test_calendar_range_repairs_using_real_today_not_viewed_future_date(monkeypatch):
    from api.routers.calendar import get_calendar_range
    today = date(2026, 11, 21)
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))))
    ensure = AsyncMock()
    monkeypatch.setattr('api.routers.calendar.calendar_today', AsyncMock(return_value=today), raising=False)
    monkeypatch.setattr(SchedulingEngine, 'ensure_horizon', ensure)
    await get_calendar_range(date(2027, 2, 1), date(2027, 2, 28), db, SimpleNamespace(id=7))
    ensure.assert_awaited_once_with(db, 7, today)
@pytest.mark.asyncio
@pytest.mark.parametrize('lookup', ['day', 'pinned'])
async def test_day_lookups_repair_using_account_clock_not_viewed_date(monkeypatch, lookup):
    from api.routers.calendar import get_day_context, get_day_by_id
    today = date(2026, 11, 21)
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)))
    ensure = AsyncMock()
    monkeypatch.setattr('api.routers.calendar.calendar_today', AsyncMock(return_value=today))
    monkeypatch.setattr(SchedulingEngine, 'ensure_horizon', ensure)
    if lookup == 'day':
        await get_day_context(date(2027, 2, 1), db, SimpleNamespace(id=7))
    else:
        await get_day_by_id(22, db, SimpleNamespace(id=7))
    ensure.assert_awaited_once_with(db, 7, today)