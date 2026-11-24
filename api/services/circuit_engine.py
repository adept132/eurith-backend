from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import count

from api.schemas.circuit import CircuitAttempt, CircuitFact, CircuitMember, FixedCircuitBlock


@dataclass
class FixedRoundSummary:
    completed_rounds: int
    current_round: int | None
    performed_by_member: dict[str, set[int]]
    pending_members: list[str]
    has_incomplete_round: bool


def completed_work_rounds(sets) -> set[int]:
    work = sorted(
        (row for row in sets if getattr(row, "is_completed", False)
         and getattr(row, "set_type", "normal") in (None, "normal")
         and getattr(row, "parent_set_id", None) is None
         and getattr(row, "circuit_attempt_id", None) is None),
        key=lambda row: row.set_number,
    )
    explicit = {row.superset_round for row in work if getattr(row, "superset_round", None)}
    missing_rounds = (number for number in count(1) if number not in explicit)
    return explicit | {next(missing_rounds) for row in work if not getattr(row, "superset_round", None)}


def summarize_fixed_rounds(members, planned_rounds=None, skips=()) -> FixedRoundSummary:
    performed = {member: completed_work_rounds(sets) for member, sets, _ in members}
    skipped = {(slot["member_id"], slot["round_number"]) for slot in skips}
    latest_round = max((max(rounds, default=0) for rounds in performed.values()), default=0)
    horizon = planned_rounds or max(
        latest_round + 1, max((slot[1] + 1 for slot in skipped), default=1),
    )
    completed = 0
    current = None
    pending = []
    incomplete = False
    for number in range(1, horizon + 1):
        required = [member for member, _, target in members
                    if planned_rounds is not None or target is None or number <= target]
        if not required:
            continue
        done = [member for member in required if number in performed[member]]
        completed += int(len(done) == len(required))
        missing = [member for member in required
                   if number not in performed[member] and (member, number) not in skipped]
        if current is None and missing:
            current, pending = number, missing
            incomplete = bool(done or len(missing) != len(required))
    return FixedRoundSummary(completed, current, performed, pending, incomplete)


@dataclass
class CircuitSummary:
    completed_rounds: int
    planned_rounds: int | None
    pending_positions: list[tuple[int, str]]
    skipped_positions: list[tuple[int, str]]
    partial_round: dict[str, float]
    progress: tuple[int, int, float]


def summarize_circuit(attempt: CircuitAttempt, facts: list[CircuitFact]) -> CircuitSummary:
    block = attempt.block
    members = block.members
    counts = defaultdict(float)
    skipped = {(slot.round_number, slot.member_id) for slot in attempt.skipped_positions}
    for fact in facts:
        position = fact.position
        if position.attempt_id != attempt.attempt_id or fact.set_type != "normal":
            continue
        key = (position.round_number, position.member_id)
        if fact.state == "skipped":
            skipped.add(key)
        elif fact.state == "performed":
            counts[key] = fact.actual_value
    skipped.difference_update(counts)
    fixed = block.mode == "fixed_rounds"
    planned = block.planned_rounds if fixed else None
    maximum = planned or max((key[0] for key in counts), default=0) + 1
    complete = 0
    pending = []
    partial = {}
    progress = (0, 0, 0.0)
    for number in range(1, maximum + 1):
        full = True
        for index, member in enumerate(members):
            key = (number, member.member_id)
            value = counts.get(key, 0.0)
            if (value > 0 if fixed else value >= member.target):
                continue
            if full and not fixed and not pending:
                progress = (number - 1, index, value)
            full = False
            if key not in skipped:
                pending.append(key)
        if full:
            complete += 1
        elif not partial:
            partial = {member.member_id: counts[number, member.member_id]
                       for member in members if (number, member.member_id) in counts}
    return CircuitSummary(complete, planned, pending, sorted(skipped), partial, progress)


def plan_circuit_blocks(rows, definitions=None, rest_for=None):
    groups = defaultdict(list)
    for row in sorted(rows, key=lambda row: row.order_index):
        if row.superset_group_id:
            groups[str(row.superset_group_id)].append(row)
    blocks = {}
    for definition in definitions or []:
        group = groups.get(definition.group_id, [])
        if definition.group_id in blocks or [row.exercise_id for row in group] != [
            member.exercise_id for member in definition.members
        ]:
            raise ValueError("circuit members must match the plan group in order")
        if definition.mode == "fixed_rounds" and any(
            row.target_sets != definition.planned_rounds for row in group
        ):
            raise ValueError("fixed circuit assignments must match the round count")
        blocks[definition.group_id] = definition
    for group_id, group in groups.items():
        if group_id in blocks or len(group) < 4:
            continue
        if len({row.target_sets for row in group}) != 1:
            raise ValueError("large fixed circuit assignments must match")
        blocks[group_id] = FixedCircuitBlock(
            mode="fixed_rounds", group_id=group_id, planned_rounds=group[0].target_sets,
            rest_seconds=max(rest_for(row) for row in group) if rest_for else 0,
            members=[
                CircuitMember(member_id=str(row.exercise_id), exercise_id=row.exercise_id,
                              metric=getattr(row, "tracking_metric", "reps"))
                for row in group
            ],
        )
    return list(blocks.values())


def has_open_timed_circuit(workout, group_id=None) -> bool:
    return any(
        item["block"]["mode"] == "timed_amrap" and item["status"] != "saved"
        and (group_id is None or item["group_id"] == str(group_id))
        for item in getattr(workout, "circuit_attempts", None) or []
    )


def circuit_tonnage(fact: dict) -> float:
    if fact["state"] != "performed" or fact["metric"] != "reps":
        return 0.0
    segments = fact.get("segments") or [
        {"value": fact.get("actual_value") or 0, "load": fact.get("load")},
    ]
    return sum(segment["value"] * (segment.get("load") or 0) for segment in segments)


def compare_amrap(left: CircuitSummary, right: CircuitSummary) -> int:
    return (left.progress > right.progress) - (left.progress < right.progress)
