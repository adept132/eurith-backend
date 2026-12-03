from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from fastapi import Header
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
import pytest

from api.main import app
from api.services.app_user_service import get_current_app_user
from api.services.models import AppUser, WorkoutSession
from api.services.social.models import SocialGoal


@pytest.mark.parametrize("ended", [False, True])
async def test_two_accounts_friendship_goal_and_journal(db, test_user, ended):
    other = AppUser(firebase_uid=f"social-{uuid4()}", email=f"social-{uuid4()}@example.com")
    db.add(other)
    await db.flush()
    other_id = other.id
    await db.commit()
    identities = {"one": test_user, "two": other}
    previous = app.dependency_overrides.get(get_current_app_user)

    async def current_user(authorization: str = Header()):
        return identities[authorization]

    app.dependency_overrides[get_current_app_user] = current_user
    try:
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                        headers={"Authorization": "one"}) as one,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                        headers={"Authorization": "two"}) as two,
        ):
            a = (await one.post("/social/me", data={"nickname": "Same"})).json()["profile_id"]
            b = (await two.post("/social/me", data={"nickname": "Same"})).json()["profile_id"]
            assert a != b
            assert (await one.get(f"/social/profiles/{b}")).json()["relation"] == "none"
            sent = await one.post("/social/friend-requests", json={"profile_id": b})
            assert sent.status_code == 200
            request_id = sent.json()["request_id"]
            crossed = await two.post("/social/friend-requests", json={"profile_id": a})
            assert crossed.json()["request_id"] == request_id
            assert crossed.json()["profile"]["relation"] == "incoming_pending"
            assert (await one.post(f"/social/friend-requests/{request_id}/accept")).status_code == 404
            assert (await two.post(f"/social/friend-requests/{request_id}/accept")).status_code == 200
            assert (await one.get(f"/social/profiles/{b}")).json()["relation"] == "friends"

            made = await one.post("/social/groups", json={"name": "Team", "friend_profile_ids": [b]})
            assert made.status_code == 201
            group = made.json()["group_id"]
            route = f"/social/groups/{group}"
            assert (await two.get(route)).status_code == 404
            assert (await two.post(f"{route}/membership/accept")).status_code == 204
            draft = await one.put(f"{route}/goal-draft", json={
                "timezone": "Europe/Moscow", "default_target": 2, "overrides": {b: 4},
            })
            assert draft.status_code == 200
            start = {"draft_revision": draft.json()["draft_revision"]}
            goal = await one.post(f"{route}/goals", json=start)
            assert goal.status_code == 201
            goal_data = goal.json()
            goal_id = goal_data["goal_id"]
            assert (await one.post(f"{route}/goals", json=start)).json()["goal_id"] == goal_id

            at = datetime.fromisoformat(goal_data["starts_at"])
            for provenance in (None, "strong"):
                db.add(WorkoutSession(app_user_id=test_user.id, source="free", status="finished",
                                      started_at=at - timedelta(minutes=45), finished_at=at,
                                      import_source=provenance))
            await db.commit()
            goal_route = f"/social/goals/{goal_id}"
            for client in (one, two):
                result = await client.get(goal_route)
                assert result.status_code == 200
                assert {r["profile"]["profile_id"]: (r["completed"], r["target"])
                        for r in result.json()["participants"]} == {a: (1, 2), b: (0, 4)}
            await db.execute(delete(WorkoutSession).where(
                WorkoutSession.app_user_id == test_user.id, WorkoutSession.import_source.is_(None)
            ))
            await db.commit()
            result = (await two.get(goal_route)).json()
            assert next(r for r in result["participants"] if r["profile"]["profile_id"] == a)["completed"] == 0
            if ended:
                goal_row = await db.get(SocialGoal, UUID(goal_id))
                now = datetime.now(timezone.utc)
                goal_row.starts_at, goal_row.ends_at = now - timedelta(days=8), now - timedelta(days=1)
                for user_id, target in ((test_user.id, 2), (other_id, 4)):
                    for _ in range(target):
                        db.add(WorkoutSession(
                            app_user_id=user_id, source="free", status="finished",
                            started_at=now - timedelta(days=3, hours=1), finished_at=now - timedelta(days=3),
                        ))
                await db.commit()
                assert (await one.get(goal_route)).json()["outcome"] == "met"
            assert (await two.delete(f"{route}/membership/me")).status_code == 204
            assert (await two.get(goal_route)).status_code == 404
            after = (await one.get(goal_route)).json()
            assert {"state": "left"} in after["participants"]
            if ended:
                assert after["outcome"] == "met"
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_current_app_user, None)
        else:
            app.dependency_overrides[get_current_app_user] = previous
        await db.execute(delete(AppUser).where(AppUser.id == other_id))
        await db.commit()
