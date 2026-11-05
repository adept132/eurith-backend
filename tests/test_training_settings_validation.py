from types import SimpleNamespace as S
import pytest
from pydantic import ValidationError
from api.schemas.оnboarding import OnboardingWidgetRequest
from api.services.training_settings_validation import validate_frequency_patch, validate_custom_budget,needs_budget_recalculation
from api.services.volume_calculator import calculate_volume_budget

@pytest.mark.parametrize('payload',[{'training_frequency':0},{'training_frequency':15},{'microcycle_length':1},{'microcycle_length':15},{'experience_level':'expert'}])
def test_frequency_and_level_have_explicit_bounds(payload):
    with pytest.raises(ValidationError):OnboardingWidgetRequest(**payload)

def test_partial_cycle_edit_validates_against_saved_frequency():
    profile=S(training_frequency=5,microcycle_length=7)
    with pytest.raises(ValueError):validate_frequency_patch(profile,OnboardingWidgetRequest(microcycle_length=3))
    assert validate_frequency_patch(profile,OnboardingWidgetRequest(training_frequency=4,microcycle_length=8))==(4,8)

def test_custom_budget_cannot_forge_caps_minimums_or_totals():
    profile=S(experience_level='advanced',volume_budget={'meta':{'focus_muscles':[]}})
    valid=calculate_volume_budget('advanced',[])
    assert validate_custom_budget(profile,valid).meta.total_weekly_sets==sum(x.target_sets for x in valid.weekly_targets.values())
    forged=valid.model_copy(deep=True);forged.constraints.systemic_cap_per_week=9999
    with pytest.raises(ValueError):validate_custom_budget(profile,forged)
    forged=valid.model_copy(deep=True);forged.weekly_targets['chest'].target_sets=0;forged.weekly_targets['chest'].min_floor=0
    with pytest.raises(ValueError):validate_custom_budget(profile,forged)
    forged=valid.model_copy(deep=True);forged.meta.total_weekly_sets=1
    with pytest.raises(ValueError):validate_custom_budget(profile,forged)

def test_nonadvanced_custom_budget_is_rejected():
    with pytest.raises(ValueError):validate_custom_budget(S(experience_level='beginner',volume_budget={}),calculate_volume_budget('beginner',[]))

def test_frequency_only_change_keeps_a_valid_manual_weekly_budget():
    profile=S(experience_level='advanced',volume_budget={'existing':'custom'})
    assert not needs_budget_recalculation(profile,OnboardingWidgetRequest(training_frequency=4,microcycle_length=8))
    assert needs_budget_recalculation(profile,OnboardingWidgetRequest(experience_level='beginner'))
    assert needs_budget_recalculation(profile,OnboardingWidgetRequest(focus_muscles=[]))
