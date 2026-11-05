"""Validate user-editable values against server-owned program constraints."""
from api.schemas.оnboarding import OnboardingWidgetRequest,VolumeBudget
from api.services.volume_calculator import calculate_volume_budget

def needs_budget_recalculation(profile,payload:OnboardingWidgetRequest)->bool:
    return (not profile.volume_budget or payload.focus_muscles is not None
        or (payload.experience_level is not None and payload.experience_level!=profile.experience_level))


def validate_frequency_patch(profile,payload:OnboardingWidgetRequest)->tuple[int,int]:
    frequency=payload.training_frequency if payload.training_frequency is not None else getattr(profile,'training_frequency',None) or 3
    length=payload.microcycle_length if payload.microcycle_length is not None else getattr(profile,'microcycle_length',None) or 7
    if not 1<=frequency<=length or not 2<=length<=14:
        raise ValueError('Workout frequency must fit within the cycle length')
    return frequency,length

def validate_custom_budget(profile,payload:VolumeBudget)->VolumeBudget:
    if profile.experience_level!='advanced':raise ValueError('Manual volume requires advanced experience')
    focus=(profile.volume_budget or {}).get('meta',{}).get('focus_muscles',[])
    trusted=calculate_volume_budget(profile.experience_level,focus)
    if payload.constraints!=trusted.constraints:raise ValueError('Volume limits are server-controlled')
    if set(payload.weekly_targets)!=set(trusted.weekly_targets):raise ValueError('Muscle targets do not match the profile')
    if payload.meta.focus_muscles!=trusted.meta.focus_muscles:raise ValueError('Change focus muscles through program settings')
    for key,row in payload.weekly_targets.items():
        expected=trusted.weekly_targets[key]
        if row.min_floor!=expected.min_floor or row.is_focus!=expected.is_focus or row.target_sets<expected.min_floor:
            raise ValueError('Muscle target is below its minimum or its metadata was changed')
    total=sum(row.target_sets for row in payload.weekly_targets.values())
    if total>trusted.constraints.systemic_cap_per_week or total!=payload.meta.total_weekly_sets:
        raise ValueError('Total volume exceeds the limit or does not match muscle targets')
    result=payload.model_copy(deep=True)
    result.meta.total_weekly_sets=total
    return result
