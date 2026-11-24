from datetime import datetime, timezone
from uuid import uuid4

import pytest

from tests.integration.test_sync_reliability import _exercise_id


@pytest.mark.asyncio
async def test_timed_plan_is_manual_and_estimated_once(client):
    exercise_ids = [await _exercise_id(client) for _ in range(4)]
    group = str(uuid4())
    exercises = [{
        "exercise_id": exercise_id, "order_index": index, "superset_group_id": group,
        "fatigue_tier": 3, "primary_muscle": f"test-muscle-{index}",
        "target_sets": 1 + index % 2,
    } for index, exercise_id in enumerate(exercise_ids)]
    block = {
        "group_id": group, "mode": "timed_amrap", "time_limit_seconds": 480,
        "members": [
            {"member_id": str(index), "exercise_id": exercise_id, "target": 10}
            for index, exercise_id in enumerate(exercise_ids)
        ],
    }
    def data(seconds):
        return {"exercises": exercises, "circuit_blocks": [{**block, "time_limit_seconds": seconds}]}

    first = await client.post("/plans/estimate-duration", json=data(480))
    second = await client.post("/plans/estimate-duration", json=data(540))
    assert first.status_code == second.status_code == 200, (first.text, second.text)
    assert second.json()["estimated_duration_seconds"] - first.json()["estimated_duration_seconds"] == 60
    new_plan = await client.post("/plans/", json={
        **data(480), "name": "Circuit pilot", "day_tag": "push", "micro_tag": "adaptive", "meso_tag": "adaptive",
    })
    assert new_plan.status_code == 201, new_plan.text
    result = await client.get(f"/plans/{new_plan.json()['plan_id']}")
    assert result.status_code == 200, result.text
    assert result.json()["circuit_blocks"][0]["time_limit_seconds"] == 480


@pytest.mark.asyncio
async def test_server_fixed_flow_advances_past_skipped_round(client):
    exercise_ids = [await _exercise_id(client), await _exercise_id(client)]
    group = str(uuid4())
    bindings = {str(index): str(uuid4()) for index in range(2)}
    block = {
        "group_id": group, "mode": "fixed_rounds", "planned_rounds": 3, "rest_seconds": 0,
        "members": [{"member_id": str(index), "exercise_id": exercise_id} for index, exercise_id in enumerate(exercise_ids)],
    }
    snapshot = {
        "client_uuid": str(uuid4()), "source": "free", "status": "active",
        "started_at": datetime.now(timezone.utc).isoformat(), "circuit_blocks": [block],
        "circuit_attempts": [{
            "attempt_id": str(uuid4()), "group_id": group, "block": block, "member_bindings": bindings,
            "status": "saved",
            "skipped_positions": [{"member_id": str(index), "round_number": 1} for index in range(2)],
        }],
        "exercises": [
            {"client_uuid": bindings[str(index)], "exercise_id": exercise_id,
             "order_index": index, "superset_group": group, "sets": []}
            for index, exercise_id in enumerate(exercise_ids)
        ],
    }
    saved = await client.post("/sync/workouts", json=snapshot)
    assert saved.status_code == 200, saved.text
    flow = await client.get(f"/workout-supersets/{group}")
    assert flow.status_code == 200, flow.text
    assert flow.json()["current_round_number"] == 2

    snapshot["base_version"] = saved.json()["sync_version"]
    snapshot["circuit_attempts"][0]["skipped_positions"].pop(0)
    reopened = await client.post("/sync/workouts", json=snapshot)
    assert reopened.status_code == 200, reopened.text
    flow = await client.get(f"/workout-supersets/{group}")
    assert flow.status_code == 200, flow.text
    assert flow.json()["current_round_number"] == 1
