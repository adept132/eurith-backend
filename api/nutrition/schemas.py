from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, field_validator, model_validator,
)


Amount = Annotated[str, StringConstraints(strict=True, pattern=r"^\d{1,6}(\.\d{1,3})?$")]
MealCategory = Literal["breakfast", "lunch", "dinner", "snack"]
TimeZoneName = Annotated[str, StringConstraints(min_length=1, max_length=64)]
Weekday = Annotated[int, Field(strict=True, ge=1, le=7)]
ExpectedRevision = Annotated[int, Field(strict=True, ge=0)]


def validate_calendar_date(value: object) -> date:
    if not isinstance(value, str) or len(value) != 10 or value[4] != "-" or value[7] != "-":
        raise ValueError("expected a date in YYYY-MM-DD format")
    return date.fromisoformat(value)


CalendarDate = Annotated[date, BeforeValidator(validate_calendar_date)]


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Nutrients(WireModel):
    kcal: Amount | None
    protein: Amount | None
    fat: Amount | None
    carb: Amount | None


class NamedData(WireModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if "\0" in value:
            raise ValueError("name contains a null character")
        return value


class FoodBasis(WireModel):
    quantity: Amount
    unit: Literal["g", "ml", "serving"]

    @field_validator("quantity")
    @classmethod
    def validate_quantity(cls, value: str) -> str:
        if Decimal(value) <= 0:
            raise ValueError("basis quantity must be positive")
        return value


class MenuPortion(WireModel):
    amount: Amount
    unit: Literal["g", "ml", "piece"]

    @field_validator("amount")
    @classmethod
    def validate_amount(cls, value: str) -> str:
        if Decimal(value) <= 0:
            raise ValueError("portion must be positive")
        return value


class MenuSource(WireModel):
    url: Annotated[str, StringConstraints(max_length=500, pattern=r"^https://\S+$")]
    market: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
    publication_date: CalendarDate | None = None
    retrieved_on: CalendarDate
    page: Annotated[int, Field(strict=True, ge=1)]
    kind: Literal["dish", "set", "combo"]
    size: Annotated[str, StringConstraints(min_length=1, max_length=120)] | None = None
    portion: MenuPortion


class FoodData(NamedData):
    nutrients: Nutrients
    basis: FoodBasis | None = None
    brand: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=160,
                                            pattern=r"^[^\x00]+$")] | None = None
    barcode: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=64,
                                              pattern=r"^[^\x00]+$")] | None = None
    source: Literal["label_scan", "shared_catalog", "official_menu", "recipe"] | None = None
    menu_source: MenuSource | None = None
    recipe_id: UUID | None = None

    @model_validator(mode="after")
    def validate_source_details(self):
        if (self.source == "official_menu") != (self.menu_source is not None):
            raise ValueError("official menu food requires menu source")
        if (self.source == "recipe") != (self.recipe_id is not None):
            raise ValueError("recipe food requires recipe id")
        return self

    @property
    def base_quantity(self) -> str:
        return self.basis.quantity if self.basis is not None else "100"

    @property
    def base_unit(self) -> str:
        return self.basis.unit if self.basis is not None else "g"


class LabelConfirmation(WireModel):
    scan_id: UUID
    attempt_id: UUID
    basis_kind: Literal["100g", "100ml", "serving"]
    barcode_source: Literal["ml_kit"] | None = None


class MealLineData(WireModel):
    id: UUID
    food_id: UUID
    food_revision: Literal[1] = 1
    catalog_fdc_id: Annotated[int, Field(strict=True, gt=0)] | None = None
    quantity_g: Amount | None = None
    quantity: Amount | None = None
    food: FoodData
    label_confirmation: LabelConfirmation | None = None

    @model_validator(mode="after")
    def validate_amount(self):
        amount, incompatible = ((self.quantity_g, self.quantity) if self.food.base_unit == "g"
                                else (self.quantity, self.quantity_g))
        if amount is None or incompatible is not None or Decimal(amount) <= 0:
            raise ValueError("expected exactly one positive quantity in the food basis unit")
        return self

    @property
    def amount(self) -> str:
        if self.quantity_g is not None:
            return self.quantity_g
        assert self.quantity is not None
        return self.quantity


class MealData(WireModel):
    occurred_at: AwareDatetime
    diary_date: date
    timezone: TimeZoneName
    category: MealCategory
    lines: list[MealLineData] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_diary_date(self):
        if self.occurred_at.astimezone(diary_zone(self.timezone)).date() != self.diary_date:
            raise ValueError("diary date does not match the time of the meal in the given time zone")
        return self


def diary_zone(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("expected an IANA time zone") from None


class RecipeData(WireModel):
    yield_g: Amount
    serving_g: Amount
    food_id: UUID

    @model_validator(mode="after")
    def validate_weights(self):
        if not 0 < Decimal(self.serving_g) <= Decimal(self.yield_g):
            raise ValueError("expected a positive serving no larger than the recipe yield")
        return self


class DishData(NamedData):
    items: list[MealLineData] = Field(min_length=1, max_length=100)
    recipe: RecipeData | None = None


class RoutineVariant(WireModel):
    id: UUID
    dish_id: UUID


class RoutineData(NamedData):
    timezone: TimeZoneName
    category: MealCategory
    days: list[Weekday] = Field(min_length=1, max_length=7)
    variants: list[RoutineVariant] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_schedule(self):
        diary_zone(self.timezone)
        if len(set(self.days)) != len(self.days):
            raise ValueError("routine days must be unique")
        if len({variant.id for variant in self.variants}) != len(self.variants):
            raise ValueError("routine variant ids must be unique")
        return self


class OccurrenceData(WireModel):
    routine_id: UUID
    diary_date: date
    occurred_at: AwareDatetime
    variant_id: UUID | None
    portion_factor: Amount | None = None
    recipe_portion_g: Amount | None = None
    meal: MealData | None

    @model_validator(mode="after")
    def validate_action(self):
        fields = (self.variant_id, self.portion_factor, self.recipe_portion_g, self.meal)
        if all(field is None for field in fields):
            return self
        portion = self.recipe_portion_g if self.recipe_portion_g is not None else self.portion_factor
        if (self.variant_id is None or self.meal is None or portion is None or Decimal(portion) <= 0
                or (self.portion_factor is not None and self.recipe_portion_g is not None)):
            raise ValueError("confirmation requires a variant, one positive portion, and meal")
        return self


class BirthDateRequest(WireModel):
    action: Literal["confirm", "enter", "correct"]
    expected_birth_date_revision: int = Field(ge=0)
    birth_date: Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None = None


class DayStatusRequest(WireModel):
    expected_revision: ExpectedRevision
    status: Literal["partial", "complete"]


class ManualTargets(WireModel):
    kcal: Amount
    protein: Amount
    fat: Amount
    carb: Amount

    @field_validator("kcal")
    @classmethod
    def positive_energy(cls, value: str) -> str:
        if Decimal(value) <= 0:
            raise ValueError("kcal must be positive")
        return value


class ManualTargetsRequest(WireModel):
    expected_revision: ExpectedRevision
    effective_date: CalendarDate
    targets: ManualTargets
    physical_goal_revision: ExpectedRevision | None = None
    timezone: TimeZoneName = "UTC"

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        diary_zone(value)
        return value


class PhysicalGoalRevisionRequest(WireModel):
    expected_revision: ExpectedRevision


class PhysicalGoalLinkRequest(PhysicalGoalRevisionRequest):
    linked: Annotated[bool, Field(strict=True)]


class DeleteMealData(WireModel):
    pass


class Operation(WireModel):
    operation_id: UUID
    entity_type: Literal["food", "meal", "dish", "routine", "occurrence"]
    entity_id: UUID
    base_revision: ExpectedRevision
    schema_version: Literal[1]
    command: Literal["create", "replace", "delete"]
    payload: dict

    @model_validator(mode="after")
    def validate_revision(self):
        if self.command == "create":
            if self.base_revision != 0:
                raise ValueError("create requires base revision zero")
        elif (self.base_revision == 0 or (self.entity_type, self.command) not in {
            ("meal", "replace"), ("meal", "delete"), ("dish", "replace"),
        }):
            raise ValueError("expected a supported replacement or deletion with a positive base revision")
        return self


class PushRequest(WireModel):
    protocol_version: Literal[1]
    epoch: UUID
    operations: list[Operation] = Field(min_length=1, max_length=50)


class BootstrapRequest(WireModel):
    epoch: UUID
    bootstrap_id: UUID


def decimal_text(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP), "f")


def calculate_amounts(nutrients: Nutrients, quantity: str, base_quantity: str = "100") -> dict[str, str | None]:
    amount = Decimal(quantity)
    basis = Decimal(base_quantity)
    return {
        key: decimal_text(Decimal(value) * amount / basis) if value is not None else None
        for key, value in nutrients.model_dump().items()
    }
