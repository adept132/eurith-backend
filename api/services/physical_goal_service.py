from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.models import NutritionProfile
from api.services.models import SharedPhysicalGoal


def physical_goal_payload(goal: SharedPhysicalGoal | None) -> dict:
    return {"title": goal.title, "revision": goal.revision} if goal is not None else {"title": None, "revision": 0}


def require_physical_goal_revision(goal: SharedPhysicalGoal | None, expected_revision: int) -> None:
    if expected_revision != (goal.revision if goal is not None else 0):
        raise HTTPException(409, {"code": "physical_goal_revision_conflict"})


async def update_physical_goal(db: AsyncSession, owner: int, title: str | None,
                               expected_revision: int) -> SharedPhysicalGoal | None:
    # Shared goal changes and Nutrition decisions serialize on the AppUser row.
    goal = await db.get(SharedPhysicalGoal, owner)
    require_physical_goal_revision(goal, expected_revision)
    if title == (goal.title if goal is not None else None):
        return goal
    if goal is None:
        goal = SharedPhysicalGoal(app_user_id=owner, title=title, revision=1)
        db.add(goal)
    else:
        goal.title = title
        goal.revision += 1
    if title is None:
        profile = await db.get(NutritionProfile, owner)
        if profile is not None:
            profile.physical_goal_reviewed_revision = None
    return goal
