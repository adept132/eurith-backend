"""Calendar selection only. Never starts sessions or changes historical records."""
from datetime import date
from api.schemas.plan import PlanAssignmentRequest

def _assignable(day, today: date) -> bool:
    return (day.target_date >= today and day.status == 'planned'
            and not day.is_rest_day and not day.is_blackout
            and day.actual_workout_session_id is None
            and not (day.obligation_snapshot or {}).get('cancellation'))

def select_assignment_days(days, reference, request: PlanAssignmentRequest, today: date):
    if not _assignable(reference, today):
        raise ValueError('The selected date is not an available training day')
    if request.scope == 'same_slot' and (reference.user_microcycle_id is None or reference.microcycle_day_number is None):
        raise ValueError('This training day has no recurring cycle position')
    result=[]
    for day in days:
        if not _assignable(day,today) or day.day_tag != reference.day_tag:
            continue
        if request.scope == 'date':
            match=day.target_date == request.target_date
        else:
            match=day.block_id == reference.block_id
            if request.scope == 'same_slot':
                match=match and day.user_microcycle_id==reference.user_microcycle_id and day.microcycle_day_number==reference.microcycle_day_number
            if request.scope == 'all_similar_type_days':
                match=match and day.micro_tag==reference.micro_tag
        if match:result.append(day)
    return result

def describe_assignment(days,reference,request:PlanAssignmentRequest,today:date):
    targets=select_assignment_days(days,reference,request,today)
    if not targets:raise ValueError('No eligible days in the current schedule')
    return dict(scope=request.scope,target_date=request.target_date.isoformat(),
        calendar_day_ids=[day.id for day in targets],assigned_count=len(targets),
        first_date=min(day.target_date for day in targets).isoformat(),
        last_date=max(day.target_date for day in targets).isoformat(),
        schedule_end=max(day.target_date for day in days if day.block_id==reference.block_id).isoformat())
