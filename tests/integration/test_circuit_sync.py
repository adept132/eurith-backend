import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from api.services.models import WorkoutSession, WorkoutSessionExercise
from app.database import SessionLocal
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

    stopped = started + timedelta(seconds=30)
    snapshot["status"] = "finished"
    snapshot["finished_at"] = stopped.isoformat()
    snapshot["base_version"] = accepted.json()["sync_version"]
    snapshot["circuit_attempts"] = [{
        **accepted.json()["workout"]["circuit_attempts"][0], "status": "saved",
        "stop_reason": "manual", "stopped_at": stopped.isoformat(),
    }]
    row["circuit_fact"]["load"] = None
    saved = await client.post("/sync/workouts", json=snapshot)
    assert saved.status_code == 200, saved.text

    endpoint = f"/exercises/{exercise_ids[0]}/last-performance"
    ordinary = await client.get(endpoint)
    assert ordinary.status_code == 200, ordinary.text
    assert ordinary.json()["sets"][0]["weight"] is None
    circuit = await client.get(endpoint, params={"for_circuit": True})
    assert circuit.status_code == 200, circuit.text
    assert circuit.json()["workout_id"] == saved.json()["workout"]["id"]
    result = circuit.json()["sets"][0]
    assert (result["weight"], result["reps"], result["effort_level"]) == (35.0, None, None)


@pytest.mark.asyncio
async def test_finds_the_last_comparable_circuit_beyond_recent_workouts(client, test_user):
    exercise_ids = [await _exercise_id(client), await _exercise_id(client)]
    oldest = datetime.now(timezone.utc) - timedelta(days=4)
    comparable_id = str(uuid4())
    async with SessionLocal() as session:
        for index in range(52):
            duration = 480 if index == 0 else 240
            started = oldest + timedelta(hours=index)
            stopped = started + timedelta(seconds=duration)
            group = str(uuid4())
            bindings = [str(uuid4()), str(uuid4())]
            block = {
                "group_id": group, "mode": "timed_amrap", "time_limit_seconds": duration,
                "members": [
                    {"member_id": "reps", "exercise_id": exercise_ids[0], "metric": "reps", "target": 10, "load": 40},
                    {"member_id": "plank", "exercise_id": exercise_ids[1], "metric": "seconds", "target": 20},
                ],
            }
            session.add(WorkoutSession(
                app_user_id=test_user.id, source="free", status="finished",
                started_at=started, finished_at=stopped, client_uuid=str(uuid4()),
                circuit_blocks=[block], circuit_attempts=[{
                    "attempt_id": comparable_id if index == 0 else str(uuid4()), "group_id": group,
                    "block": block, "member_bindings": dict(zip(("reps", "plank"), bindings)),
                    "started_at": started.isoformat(), "deadline_at": stopped.isoformat(),
                    "stopped_at": stopped.isoformat(), "stop_reason": "deadline", "status": "saved",
                }],
                exercises=[
                    WorkoutSessionExercise(exercise_id=exercise_id, order_index=position,
                                           client_uuid=bindings[position], superset_group=group)
                    for position, exercise_id in enumerate(exercise_ids)
                ],
            ))
        await session.commit()

    endpoint = f"/workout-supersets/circuit-history/{exercise_ids[0]}"
    recent = await client.get(endpoint)
    assert recent.status_code == 200, recent.text
    assert len(recent.json()) == 50
    assert all(item["attempt"]["attempt_id"] != comparable_id for item in recent.json())
    assignment_key = json.dumps([480, [[exercise_ids[0], "reps", 10, 40], [exercise_ids[1], "seconds", 20, None]]])
    matching = await client.get(endpoint, params={"assignment_key": assignment_key})
    assert matching.status_code == 200, matching.text
    assert [item["attempt"]["attempt_id"] for item in matching.json()] == [comparable_id]
    excluded = await client.get(endpoint, params={"assignment_key": assignment_key, "before": oldest.isoformat()})
    assert excluded.status_code == 200, excluded.text
    assert excluded.json() == []
