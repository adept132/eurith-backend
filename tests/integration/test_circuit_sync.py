from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from tests.integration.test_sync_reliability import _exercise_id


@pytest.mark.asyncio
async def test_legacy_snapshot_preserves_circuit_fields(client):
    exercise_ids = [await _exercise_id(client), await _exercise_id(client)]
    group, workout_uuid, attempt_id, set_uuid = (str(uuid4()) for _ in range(4))
    bindings = [str(uuid4()), str(uuid4())]
    started = datetime.now(timezone.utc) - timedelta(minutes=1)
    block = {
        "group_id": group, "mode": "timed_amrap", "time_limit_seconds": 480,
        "members": [
            {"member_id": str(index), "exercise_id": value, "metric": "reps", "target": 10, "load": 40}
            for index, value in enumerate(exercise_ids)
        ],
    }
    fact = {
        "position": {"attempt_id": attempt_id, "member_id": "0", "round_number": 1},
        "client_uuid": set_uuid, "state": "performed", "metric": "reps", "actual_value": 6, "load": 40,
    }
    snapshot = {
        "client_uuid": workout_uuid, "source": "free", "status": "active",
        "started_at": started.isoformat(), "circuit_blocks": [block],
        "circuit_attempts": [{
            "attempt_id": attempt_id, "group_id": group, "block": block,
            "member_bindings": dict(zip(("0", "1"), bindings)), "started_at": started.isoformat(),
            "deadline_at": (started + timedelta(seconds=480)).isoformat(),
        }],
        "exercises": [
            {"client_uuid": bindings[index], "exercise_id": value, "order_index": index,
             "superset_group": group, "sets": [
                {"client_uuid": set_uuid, "set_number": 1, "superset_round": 1,
                 "circuit_attempt_id": attempt_id, "circuit_fact": fact},
             ] if index == 0 else []}
            for index, value in enumerate(exercise_ids)
        ],
    }
    first = await client.post("/sync/workouts", json=snapshot)
    assert first.status_code == 200, first.text
    snapshot.pop("circuit_blocks")
    snapshot.pop("circuit_attempts")
    row = snapshot["exercises"][0]["sets"][0]
    row.pop("circuit_fact")
    row.pop("circuit_attempt_id")
    snapshot["base_version"] = first.json()["sync_version"]
    repeat = await client.post("/sync/workouts", json=snapshot)
    assert repeat.status_code == 200, repeat.text
    detail = repeat.json()["workout"]
    assert detail["circuit_attempts"][0]["attempt_id"] == attempt_id
    assert detail["exercises"][0]["sets"][0]["circuit_fact"]["actual_value"] == 6
    conflicting = await client.post("/sync/workouts", json=snapshot)
    assert conflicting.status_code == 409
    snapshot["base_version"] = repeat.json()["sync_version"]
    row.update(circuit_attempt_id=attempt_id, circuit_fact={
        **fact, "actual_value": 10,
        "segments": [{"value": 6, "load": 40}, {"value": 4, "load": 35}],
    })
    accepted = await client.post("/sync/workouts", json=snapshot)
    assert accepted.status_code == 200, accepted.text
    facts = accepted.json()["workout"]["exercises"][0]["sets"]
    assert len(facts) == 1
    assert facts[0]["circuit_fact"]["actual_value"] == 10
    assert facts[0]["weight"] is None
