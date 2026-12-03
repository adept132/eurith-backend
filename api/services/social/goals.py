from datetime import datetime, time, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.social.groups import group_not_found, load_group, require_member
from api.services.social.models import SocialGoal, SocialGoalParticipant


def goal_window(start: datetime, timezone_name: str) -> tuple[datetime, datetime]:
    tz = ZoneInfo(timezone_name)
    end_date = start.astimezone(tz).date() + timedelta(days=7)
    return start.astimezone(timezone.utc), datetime.combine(end_date, time.min, tz).astimezone(timezone.utc)


async def require_goal_participant(db: AsyncSession, goal_id: UUID, profile_id: UUID) -> SocialGoal:
    goal = await db.get(SocialGoal, goal_id)
    if goal is None:
        raise group_not_found()
    await load_group(db, goal.group_id)
    member = await require_member(db, goal.group_id, profile_id)
    row = await db.scalar(select(SocialGoalParticipant.id).where(
        SocialGoalParticipant.goal_id == goal_id, SocialGoalParticipant.membership_id == member.id,
    ))
    if row is None:
        raise group_not_found()
    return goal
