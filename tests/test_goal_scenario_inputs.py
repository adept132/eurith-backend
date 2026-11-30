from datetime import date, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from api.schemas.goal_scenarios import ScenarioInput
from api.services.goal.scenario_context import initial_draft, split_option, start_date_for, stored_gym_id


def input_fields(**overrides):
    return {
        "split_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "weekly_set_budget": 44,
        "manual_muscle_sets": {"chest": 12},
        **overrides,
    }


def test_defaults_distinguish_missing_split_and_explicit_empty_accents():
    draft = initial_draft(None, {"weekly_targets": {"chest": {"target_sets": 12}}},
                          {"accent_muscles": [], "duration_minutes": 45})
    assert draft.split_id is None
    assert draft.weekly_set_budget == 12
    assert draft.focus_muscles == []
    assert draft.duration_minutes == 45
    assert ScenarioInput(**input_fields(focus_muscles=[])).focus_muscles == []


@pytest.mark.parametrize("updates", [
    {"target_rir": 5}, {"target_rir": 2.5}, {"duration_minutes": 200},
    {"weekly_set_budget": 11}, {"manual_muscle_sets": {"unknown": 12}},
    {"focus_muscles": ["chest", "quads", "triceps"]},
])
def test_invalid_scenario_fields_are_rejected(updates):
    with pytest.raises(ValidationError):
        ScenarioInput(**input_fields(**updates))


def test_long_cycle_exposes_slots_and_normalized_frequency():
    result = split_option(UUID(int=1), "Long cycle", 8, 4)
    assert (result.training_slots, result.cycle_days, result.sessions_per_week) == (4, 8, 3.5)


def test_start_is_next_local_date():
    instant = datetime(2026, 11, 30, 22, tzinfo=ZoneInfo("UTC"))
    assert start_date_for(instant, ZoneInfo("Europe/Moscow")) == date(2026, 12, 2)


def test_invalid_stored_gym_uses_existing_generic_gym_fallback():
    assert stored_gym_id({"legacy": "gym"}) is None
    assert stored_gym_id(str(UUID(int=1))) == UUID(int=1)
