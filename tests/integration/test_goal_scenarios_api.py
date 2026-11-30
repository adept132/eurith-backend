from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from api.services.models import (
    AppUserProfile, DayBlueprint, DayMuscleTarget, Exercise, SplitBlueprint,
    SplitDaySlot, UserCalendarDay, UserGoal, UserSplit, WorkoutPlan,
)
from app.database import SessionLocal

pytestmark = pytest.mark.asyncio


async def setup(owner, exercise_id):
    async with SessionLocal() as db:
        exercise = await db.get(Exercise, exercise_id)
        exercise.main_muscle_group = "Грудь"
        exercise.category = "Базовое"
        exercise.fatigue_tier = 2
        goal = UserGoal(app_user_id=owner, goal_type="strength",
                        exercise_id=exercise_id, target_value=120, target_reps=3)
        split = SplitBlueprint(id=uuid4(), name="P119 Full Body", author_id=owner,
                               is_system=False, length_days=7)
        day = DayBlueprint(id=uuid4(), name="P119 Push", author_id=owner,
                           template_type="push", is_system=False)
        rest = DayBlueprint(id=uuid4(), name="P119 Rest", author_id=owner,
                            template_type="active_rest", is_system=False)
        day.muscle_targets = [DayMuscleTarget(muscle_group_id="chest")]
        split.slots = [SplitDaySlot(day_order=i + 1, day=day if i in (0, 2, 4) else rest)
                       for i in range(7)]
        four_days = SplitBlueprint(id=uuid4(), name="P119 Four Days", author_id=owner,
                                    is_system=False, length_days=7)
        four_days.slots = [SplitDaySlot(day_order=i + 1, day=day if i in (0, 2, 4, 5) else rest)
                          for i in range(7)]
        db.add_all([goal, split, four_days])
        profile = await db.scalar(select(AppUserProfile).where(AppUserProfile.app_user_id == owner))
        budget = {"weekly_targets": {"chest": {"target_sets": 12, "min_floor": 4}},
                  "constraints": {"max_sets_per_session_per_muscle": 8}}
        if profile:
            profile.volume_budget = budget
        else:
            db.add(AppUserProfile(app_user_id=owner, volume_budget=budget, experience_level="beginner"))
        await db.commit()
        await db.refresh(goal)
        return goal.id, str(split.id), str(four_days.id)


async def counts(owner):
    async with SessionLocal() as db:
        return tuple([await db.scalar(select(func.count()).select_from(model).where(
            model.app_user_id == owner,
        )) for model in (UserCalendarDay, UserSplit, WorkoutPlan, UserGoal)])


async def test_compare_reuses_one_snapshot_and_writes_no_user_data(
    client, auth_headers, test_user, fresh_exercise,
):
    goal_id, split_id, alternate_id = await setup(test_user.id, fresh_exercise.id)
    uri = f"/goals/{goal_id}/scenario-comparison"
    before = await counts(test_user.id)
    response = await client.get(uri, headers=auth_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["draft"]["split_id"] is None
    assert any(option["id"] == split_id for option in body["splits"])
    a = dict(body["draft"], split_id=split_id, duration_minutes=75)
    b = dict(a, split_id=alternate_id, duration_minutes=45, target_rir=3, manual_muscle_sets={"chest": 10})
    result = await client.post(uri, headers=auth_headers, json={"a": a, "b": b})
    assert result.status_code == 200, result.text
    row = result.json()
    assert all(len(row[key]["days"]) == len(row[key]["recovery"]) == 14 for key in ("a", "b"))
    assert row["a"]["weekly_targets"]["chest"] == 12
    assert row["b"]["weekly_targets"]["chest"] == 10
    assert (row["a"]["summary"]["sessions"], row["b"]["summary"]["sessions"]) == (3, 4), row
    assert row["b"]["summary"]["target_sessions"] == 4
    assert all(exercise["rir"] == 3 for day in row["b"]["days"] for exercise in day["exercises"])
    assert date.fromisoformat(row["a"]["summary"]["start_date"]).isoformat() == row["start_date"]
    same = await client.post(uri, headers=auth_headers, json={"a": a, "b": a})
    assert same.status_code == 200, same.text
    assert same.json()["a"] == same.json()["b"]
    invalid = await client.post(uri, headers=auth_headers, json={"a": a, "b": dict(b, split_id=str(uuid4()))})
    assert invalid.status_code == 422
    assert await counts(test_user.id) == before
    foreign = await client.get("/goals/999999999/scenario-comparison", headers=auth_headers)
    assert foreign.status_code == 404
