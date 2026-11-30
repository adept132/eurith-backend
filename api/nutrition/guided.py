from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, Field, StringConstraints, field_validator
from sqlalchemy import Date, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.admission import Account, fail
from api.nutrition.ledger import nutrient_payload
from api.nutrition.schemas import (
    Amount, CalendarDate, ExpectedRevision, ManualTargets, TimeZoneName, WireModel, decimal_text, diary_zone,
)
from api.nutrition.settings import current_goal, goal_payload, save_goal
from api.services.analytics.state import mark_dirty
from api.services.body_service import append_body_entry
from api.services.models import UserAnthropometry


METHOD = "mifflin_st_jeor_v1"
Sex = Literal["male", "female"]
Activity = Literal["low", "light", "moderate", "high", "very_high"]
Phase = Literal["loss", "maintain", "gain"]
WeeklyRate = Annotated[str, StringConstraints(strict=True, pattern=r"^[+-]?\d{1,2}(\.\d{1,3})?$")]

# Application estimates. Mifflin–St Jeor describes resting energy, not the multipliers,
# calorie adjustment, weekly rates or safety bounds used by this starting method.
ACTIVITY_FACTORS = {"low": Decimal("1.2"), "light": Decimal("1.375"), "moderate": Decimal("1.55"),
                    "high": Decimal("1.725"), "very_high": Decimal("1.9")}
PHASE_DIRECTION = {"loss": -1, "maintain": 0, "gain": 1}
DEFAULT_WEEKLY_RATES = {"loss": Decimal("-0.25"), "maintain": Decimal(0), "gain": Decimal("0.15")}
MAX_GUIDED_KCAL = Decimal(5500)
MAX_RECORDED_WEIGHT_KG = 500


class GuidedInputs(WireModel):
    sex: Sex | None
    height_cm: Amount | None
    weight_kg: Amount | None
    activity: Activity | None
    phase: Phase
    weekly_rate_pct: WeeklyRate | None = None
    timezone: TimeZoneName
    applicability: Literal["eligible", "not_suitable", "unsure"]

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        diary_zone(value)
        return value


class GuidedTargetsRequest(GuidedInputs):
    expected_revision: ExpectedRevision
    physical_goal_revision: ExpectedRevision | None = None
    effective_date: CalendarDate
    targets: ManualTargets
    method: Literal["mifflin_st_jeor_v1"]
    confirmed: Annotated[bool, Field(strict=True)]

    @field_validator("confirmed")
    @classmethod
    def explicit_confirmation(cls, value: bool) -> bool:
        if not value:
            raise ValueError("guided targets require explicit confirmation")
        return value


class WeightEntryRequest(WireModel):
    client_uuid: UUID
    weight_kg: Amount
    measured_at: AwareDatetime
    timezone: TimeZoneName

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        diary_zone(value)
        return value

    @field_validator("weight_kg")
    @classmethod
    def valid_weight(cls, value: str) -> str:
        if not 0 < Decimal(value) <= MAX_RECORDED_WEIGHT_KG:
            raise ValueError("weight must be greater than 0 and at most 500 kg")
        return value


def estimate(account: Account, inputs: GuidedInputs) -> dict:
    age = account.require_adult()
    # NIDDK's population cautions motivate an explicit applicability gate.
    # https://www.niddk.nih.gov/bwp
    if inputs.applicability != "eligible":
        return {"available": False, "reason": "applicability_not_confirmed"}
    if None in (inputs.sex, inputs.height_cm, inputs.weight_kg, inputs.activity):
        return {"available": False, "reason": "missing_inputs"}

    height, weight = Decimal(inputs.height_cm), Decimal(inputs.weight_kg)
    # The derivation cohort was healthy adults aged 19–78. Keep a conservative
    # starting range, including an application lower bound on BMI.
    # https://pubmed.ncbi.nlm.nih.gov/2305711/
    if not (19 <= age <= 78 and 120 <= height <= 230 and 35 <= weight <= 250
            and Decimal("18.5") <= weight / (height / 100) ** 2 <= 42):
        return {"available": False, "reason": "outside_formula_population"}
    rate = Decimal(inputs.weekly_rate_pct) if inputs.weekly_rate_pct is not None else DEFAULT_WEEKLY_RATES[inputs.phase]
    direction = PHASE_DIRECTION[inputs.phase]
    if not ((direction == -1 and Decimal("-0.5") <= rate < 0)
            or (direction == 0 and rate == 0) or (direction == 1 and 0 < rate <= Decimal("0.25"))):
        return {"available": False, "reason": "invalid_weekly_rate"}

    resting = 10 * weight + Decimal("6.25") * height - 5 * age + (5 if inputs.sex == "male" else -161)
    tdee = (resting * ACTIVITY_FACTORS[inputs.activity]).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    floor = max(Decimal(1500), resting.to_integral_value(rounding=ROUND_CEILING))
    if (tdee < floor or tdee > MAX_GUIDED_KCAL or (direction == -1 and tdee == floor)):
        return {"available": False, "reason": "unsafe_energy_estimate"}
    change = min(tdee * Decimal("0.05"), Decimal(250)) * direction
    kcal = min(MAX_GUIDED_KCAL, max(floor, (tdee + change).to_integral_value(rounding=ROUND_HALF_UP)))
    if direction != 0 and (kcal - tdee) * direction <= 0:
        return {"available": False, "reason": "unsafe_energy_estimate"}

    # 1.6 g/kg lies within the ISSN range for most exercising adults. Within a
    # bounded energy share, the application assigns 25% to fat and the rest to carbs.
    # https://pmc.ncbi.nlm.nih.gov/articles/PMC5477153/
    # https://www.nationalacademies.org/read/10872/chapter/13
    grams = Decimal("0.1")
    protein = min(Decimal("1.6") * weight, kcal * Decimal("0.35") / 4).quantize(grams, rounding=ROUND_DOWN)
    fat = (kcal * Decimal("0.25") / 9).quantize(grams, rounding=ROUND_DOWN)
    carb = (kcal - 4 * protein - 9 * fat) / 4
    return {"available": True, "method": METHOD, "resting_kcal": decimal_text(resting),
            "estimated_tdee_kcal": decimal_text(tdee),
            "targets": nutrient_payload({"kcal": kcal, "protein": protein, "fat": fat, "carb": carb}),
            "program": {"method": METHOD, "applicability": "eligible", "phase": inputs.phase, "activity": inputs.activity,
                        "weekly_rate_pct": decimal_text(rate), "timezone": inputs.timezone,
                        "safety_floor_kcal": decimal_text(floor), "estimated_tdee_kcal": decimal_text(tdee)}}


async def confirm_guided_targets(db: AsyncSession, account: Account, body: GuidedTargetsRequest):
    preview = estimate(account, body)
    if not preview["available"]:
        fail(422, preview["reason"])
    program = preview["program"]
    targets = {key: Decimal(value) for key, value in body.targets.model_dump().items()}
    kcal, protein, fat, carb = (targets[key] for key in ("kcal", "protein", "fat", "carb"))
    tdee = Decimal(program["estimated_tdee_kcal"])
    floor = Decimal(program["safety_floor_kcal"])
    energy_fraction = (kcal - tdee) / tdee
    direction = PHASE_DIRECTION[body.phase]
    weight = Decimal(body.weight_kg)
    if (not floor <= kcal <= MAX_GUIDED_KCAL or abs(energy_fraction) > Decimal("0.10")
            or (direction != 0 and energy_fraction * direction <= 0)
            or not Decimal("0.8") * weight <= protein <= Decimal("2.2") * weight
            or 4 * protein > Decimal("0.35") * kcal
            or not Decimal("0.20") * kcal <= 9 * fat <= Decimal("0.35") * kcal
            or abs(4 * protein + 9 * fat + 4 * carb - kcal) > kcal * Decimal("0.05")):
        fail(422, "guided_targets_outside_bounds")
    return await save_goal(db, account, expected_revision=body.expected_revision, effective_date=body.effective_date,
                           targets=targets, source="guided", program=program,
                           physical_goal_revision=body.physical_goal_revision, timezone=body.timezone)


def weight_payload(row: UserAnthropometry) -> dict:
    measured = row.measured_at or row.recorded_at
    zone = diary_zone(row.measured_timezone) if row.measured_timezone else timezone.utc
    day = row.measured_on or measured.astimezone(zone).date()
    identifier = row.observation_id or uuid5(NAMESPACE_URL, f"eurith/weigh-in/{row.app_user_id}/{row.id}")
    quality = "measured" if row.measured_at is not None else "date_only" if row.measured_on else "server_received"
    return {"id": str(identifier), "client_uuid": row.client_uuid, "weight_kg": decimal_text(Decimal(str(row.weight))),
            "measured_at": measured.astimezone(timezone.utc).isoformat(), "diary_date": day.isoformat(),
            "timezone": row.measured_timezone, "source": row.source_app or "eurith",
            "time_quality": quality}


async def weight_observations(db: AsyncSession, owner: int, *, since: datetime | None = None,
                              limit: int | None = None) -> list[dict]:
    timestamp = func.coalesce(UserAnthropometry.measured_at, UserAnthropometry.recorded_at)
    day = func.coalesce(UserAnthropometry.measured_on, cast(func.timezone("UTC", timestamp), Date))
    query = select(UserAnthropometry).where(
        UserAnthropometry.app_user_id == owner,
        or_(UserAnthropometry.explicit_weight.is_(True), and_(
            UserAnthropometry.explicit_weight.is_(None), UserAnthropometry.submitted_fields.contains(["weight"]),
        )),
        UserAnthropometry.weight > 0, UserAnthropometry.weight <= MAX_RECORDED_WEIGHT_KG,
    ).order_by(day.desc(), timestamp.desc(), UserAnthropometry.id.desc())
    if since is not None:
        query = query.where(or_(timestamp >= since, and_(
            UserAnthropometry.measured_at.is_(None), UserAnthropometry.measured_on >= since.date(),
        )))
    rows = await db.scalars(query.limit(limit))
    return [weight_payload(row) for row in rows]


def known_measurement(value: float | None, maximum: int) -> str | None:
    if value is None:
        return None
    amount = Decimal(str(value))
    return decimal_text(amount) if amount.is_finite() and 0 < amount <= maximum else None


async def guided_context(db: AsyncSession, account: Account) -> dict:
    age = account.require_adult()
    owner = account.shared.app_user_id
    sex = (account.shared.gender or "").strip().lower()
    if sex in {"m", "м", "мужской", "man"}:
        sex = "male"
    elif sex in {"f", "ж", "женский", "woman"}:
        sex = "female"
    height = await db.scalar(select(UserAnthropometry.height).where(
        UserAnthropometry.app_user_id == owner, UserAnthropometry.height > 0, UserAnthropometry.height <= 300,
    ).order_by(UserAnthropometry.recorded_at.desc(), UserAnthropometry.id.desc()).limit(1))
    explicit = await weight_observations(db, owner, limit=1)
    weight = explicit[0]["weight_kg"] if explicit else None
    weight_date = explicit[0]["diary_date"] if explicit else None
    legacy = False
    if not explicit:
        previous = (await db.scalars(select(UserAnthropometry).where(
            UserAnthropometry.app_user_id == owner, UserAnthropometry.explicit_weight.is_(None),
            UserAnthropometry.submitted_fields.is_(None),
            UserAnthropometry.weight > 0, UserAnthropometry.weight <= MAX_RECORDED_WEIGHT_KG,
        ).order_by(UserAnthropometry.recorded_at.desc(), UserAnthropometry.id.desc()).limit(1))).first()
        if previous is not None:
            weight = known_measurement(previous.weight, MAX_RECORDED_WEIGHT_KG)
            weight_date = previous.recorded_at.date().isoformat() if weight is not None else None
            legacy = weight is not None
    goal = await current_goal(db, owner)
    return {"age": age, "sex": sex if sex in ("male", "female") else None, "height_cm": known_measurement(height, 300),
            "weight_kg": weight, "weight_date": weight_date, "weight_legacy": legacy,
            "goal": goal_payload(goal) if goal is not None else None}


async def save_weight(db: AsyncSession, account: Account, body: WeightEntryRequest) -> dict:
    account.require_adult()
    owner = account.shared.app_user_id
    weight = Decimal(body.weight_kg)
    client_uuid = str(body.client_uuid)
    if body.measured_at > datetime.now(timezone.utc):
        fail(422, "weight_date_in_future")
    day = body.measured_at.astimezone(diary_zone(body.timezone)).date()
    changed = await append_body_entry(db, owner, weight=float(weight), client_uuid=client_uuid, measured_on=day,
                                      measured_at=body.measured_at, measured_timezone=body.timezone, source_app="nutrition")
    row = (await db.scalars(select(UserAnthropometry).where(
        UserAnthropometry.app_user_id == owner, UserAnthropometry.client_uuid == client_uuid,
    ).order_by(UserAnthropometry.id).limit(1))).first()
    if (row is None or row.source_app != "nutrition" or row.measured_at != body.measured_at
            or row.measured_timezone != body.timezone or Decimal(str(row.weight)) != weight):
        fail(409, "weight_id_reused")
    if changed:
        await mark_dirty(db, owner)
    return weight_payload(row)
