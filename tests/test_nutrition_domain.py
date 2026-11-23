from datetime import date

import pytest
from pydantic import ValidationError

from api.nutrition.admission import is_adult
from api.nutrition.schemas import FoodData, MealData, calculate_amounts


def test_age_boundary_and_leap_day():
    assert not is_adult(date(2008, 11, 23), date(2026, 11, 22))
    assert is_adult(date(2008, 11, 22), date(2026, 11, 22))
    assert not is_adult(date(2008, 2, 29), date(2026, 2, 28))
    assert is_adult(date(2008, 2, 29), date(2026, 3, 1))


def test_fixed_decimal_totals_preserve_null_and_zero():
    food = FoodData(name="Example", nutrients={"kcal": "200", "protein": "10", "fat": "5", "carb": "25"})
    assert calculate_amounts(food.nutrients, "150") == {
        "kcal": "300.000", "protein": "15.000", "fat": "7.500", "carb": "37.500",
    }
    food = FoodData(name="Example", nutrients={"kcal": "0", "protein": None, "fat": "0.001", "carb": None})
    assert calculate_amounts(food.nutrients, "50") == {
        "kcal": "0.000", "protein": None, "fat": "0.001", "carb": None,
    }


@pytest.mark.parametrize("invalid", ["1e2", "-1", "1.0001", 100, "NaN"])
def test_invalid_wire_amount(invalid):
    with pytest.raises(ValidationError):
        FoodData(name="Example", nutrients={"kcal": invalid, "protein": None, "fat": None, "carb": None})


def test_food_name_must_fit_postgres_text():
    with pytest.raises(ValidationError):
        FoodData(name="Bad\0name", nutrients=dict(kcal=None, protein=None, fat=None, carb=None))


def test_diary_day_uses_meal_time_zone():
    example = dict(occurred_at="2026-11-22T23:30:00Z", diary_date="2026-11-23",
                   timezone="Europe/Moscow", category="dinner", lines=[{
                       "id": "ac8a613c-5cfd-42ba-98d4-9b8623bb38ae",
                       "food_id": "3b7ee29a-7281-4e98-a50d-4b6bd62433bb", "quantity_g": "100",
                       "food": {"name": "Oats", "nutrients": dict(kcal=None, protein=None, fat=None, carb=None)},
                   }])
    assert MealData.model_validate(example).diary_date == date(2026, 11, 23)
    with pytest.raises(ValidationError):
        MealData.model_validate({**example, "diary_date": "2026-11-22"})
