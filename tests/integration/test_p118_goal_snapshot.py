from datetime import date

import pytest
from sqlalchemy import delete

from api.services.models import TrainingBlock, UserGoal
from api.services.periodization.repository import create_block
from api.services.periodization.types import PhaseSnapshot

pytestmark = pytest.mark.asyncio


async def create(db, user_id, block_index, goal_id=None):
    return await create_block(db, user_id, date.today(), block_index=block_index,
        phases=(PhaseSnapshot(1, 'Base', 'medium', 7),), user_meso=None, user_micro=None, review_goal_id=goal_id)


async def test_goal_snapshot_is_taken_for_new_block_and_preserved(db, test_user):
    legacy = TrainingBlock(app_user_id=test_user.id, block_index=0, microcycle_length=7,
                           start_date=date.today(), planned_end_date=date.today(), status='closed')
    db.add(legacy)
    await db.flush()
    assert legacy.review_goal_snapshot is None
    goal = UserGoal(app_user_id=test_user.id, goal_type='bodyweight', target_value=83,
                    is_primary=False, is_completed=False)
    db.add(goal)
    await db.flush()
    block = await create(db, test_user.id, 1, goal.id)
    block.status = 'closed'
    await db.flush()
    goal.target_value = 85
    await db.flush()
    successor = await create(db, test_user.id, 2, goal.id)
    await db.execute(delete(UserGoal).where(UserGoal.id == goal.id))
    await db.commit()
    await db.refresh(block)
    assert block.review_goal_snapshot['target_value'] == 83
    assert successor.review_goal_snapshot['target_value'] == 85
    assert block.review_goal_snapshot['source'] == 'assigned_goal_at_block_start'
    assert block.review_goal_snapshot['metric_key'] == 'weight'
    assert legacy.review_goal_snapshot is None
