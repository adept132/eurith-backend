from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

Metric = Literal["reps", "seconds", "steps"]
PositiveInt = Annotated[int, Field(gt=0)]
Quantity = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Load = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Key = Annotated[str, Field(min_length=1, max_length=80)]


class CircuitMember(BaseModel):
    member_id: Key
    exercise_id: PositiveInt
    metric: Metric = "reps"
    target: Quantity | None = None
    load: Load | None = None


class CircuitBlockBase(BaseModel):
    group_id: Key
    members: Annotated[list[CircuitMember], Field(min_length=2)]

    @model_validator(mode="after")
    def unique_members(self):
        if len({member.member_id for member in self.members}) != len(self.members):
            raise ValueError("duplicate circuit member")
        if len({member.exercise_id for member in self.members}) != len(self.members):
            raise ValueError("duplicate circuit exercise")
        return self


class FixedCircuitBlock(CircuitBlockBase):
    mode: Literal["fixed_rounds"]
    planned_rounds: PositiveInt
    rest_seconds: Annotated[int, Field(ge=0)] = 0


class TimedCircuitBlock(CircuitBlockBase):
    mode: Literal["timed_amrap"]
    time_limit_seconds: PositiveInt

    @model_validator(mode="after")
    def require_targets(self):
        for member in self.members:
            if member.target is None:
                raise ValueError("timed circuit members require a target")
            if member.metric != "seconds" and not member.target.is_integer():
                raise ValueError("repetition and step targets must be whole numbers")
        return self


CircuitBlock = Annotated[FixedCircuitBlock | TimedCircuitBlock, Field(discriminator="mode")]


class CircuitSlot(BaseModel):
    member_id: Key
    round_number: PositiveInt


class CircuitPosition(CircuitSlot):
    attempt_id: Key


class CircuitSegment(BaseModel):
    value: Quantity
    load: Load | None = None


class CircuitFact(BaseModel):
    position: CircuitPosition
    client_uuid: Key
    set_type: Literal["normal", "warmup", "drop"] = "normal"
    state: Literal["pending", "performed", "skipped"]
    metric: Metric
    actual_value: Quantity | None = None
    load: Load | None = None
    rir: Annotated[int, Field(ge=0, le=10)] | None = None
    apply_load_to_future: bool = False
    segments: list[CircuitSegment] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_dose(self):
        from math import isclose

        if (self.state == "performed") != (self.actual_value is not None):
            raise ValueError("only performed facts have an actual value")
        if self.segments and (
            self.actual_value is None
            or not isclose(sum(segment.value for segment in self.segments), self.actual_value)
        ):
            raise ValueError("circuit segments must add up to the actual value")
        if self.metric != "seconds" and any(
            not value.is_integer()
            for value in [self.actual_value, *(segment.value for segment in self.segments)]
            if value is not None
        ):
            raise ValueError("repetitions and steps must be whole numbers")
        return self


class CircuitAttempt(BaseModel):
    attempt_id: Key
    group_id: Key
    block: CircuitBlock
    member_bindings: dict[str, str] = Field(default_factory=dict)
    current_round: PositiveInt = 1
    current_member_id: Key | None = None
    skipped_positions: list[CircuitSlot] = Field(default_factory=list)
    started_at: datetime | None = None
    deadline_at: datetime | None = None
    stopped_at: datetime | None = None
    stop_reason: Literal["deadline", "manual"] | None = None
    status: Literal["running", "awaiting_result", "saved"] = "running"

    @model_validator(mode="after")
    def validate_attempt(self):
        from datetime import timedelta

        ids = {member.member_id for member in self.block.members}
        if self.group_id != self.block.group_id:
            raise ValueError("circuit attempt group does not match its block")
        if not self.member_bindings.keys() <= ids or len(set(self.member_bindings.values())) != len(self.member_bindings):
            raise ValueError("invalid circuit member bindings")
        if self.current_member_id is not None and self.current_member_id not in ids:
            raise ValueError("unknown current circuit member")
        if any(slot.member_id not in ids for slot in self.skipped_positions):
            raise ValueError("unknown skipped circuit member")
        if self.block.mode == "timed_amrap" and (
            self.started_at is None
            or self.started_at.tzinfo is None
            or self.deadline_at != self.started_at + timedelta(seconds=self.block.time_limit_seconds)
        ):
            raise ValueError("invalid timed circuit deadline")
        if self.block.mode == "timed_amrap":
            if self.status == "running":
                if self.stopped_at is not None or self.stop_reason is not None:
                    raise ValueError("running attempt cannot have a stop")
            elif (self.stopped_at is None or self.stopped_at.tzinfo is None or self.stop_reason is None
                  or not self.started_at <= self.stopped_at <= self.deadline_at
                  or (self.stop_reason == "deadline") != (self.stopped_at == self.deadline_at)):
                raise ValueError("invalid timed circuit stop")
        return self
