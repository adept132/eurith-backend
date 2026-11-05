from datetime import date, timedelta
from types import SimpleNamespace as S
import pytest
from api.schemas.plan import PlanAssignmentRequest
from api.services.plan_assignment import select_assignment_days, describe_assignment

TODAY=date(2026,11,5)
def day(offset,**kw):
    values=dict(id=offset+10,target_date=TODAY+timedelta(days=offset),day_tag='upper',micro_tag='medium',block_id=1,user_microcycle_id=8,microcycle_day_number=2,is_rest_day=False,is_blackout=False,status='planned',actual_workout_session_id=None,obligation_snapshot=None)
    values.update(kw);return S(**values)

def test_same_slot_is_not_every_day_with_the_same_tag():
    rows=[day(0),day(2,microcycle_day_number=4),day(7),day(14,user_microcycle_id=9)]
    request=PlanAssignmentRequest(scope='same_slot',target_date=TODAY)
    assert [r.target_date for r in select_assignment_days(rows,rows[0],request,TODAY)]==[TODAY,TODAY+timedelta(days=7)]

def test_bulk_never_rewrites_history_rest_or_completed_days():
    rows=[day(-1),day(0),day(1,status='completed'),day(2,is_rest_day=True),day(3,is_blackout=True),day(4,actual_workout_session_id=2),day(5,day_tag='lower'),day(6,obligation_snapshot={'cancellation':'changed'}),day(7)]
    request=PlanAssignmentRequest(scope='all_similar_days',target_date=TODAY)
    assert [r.id for r in select_assignment_days(rows,rows[1],request,TODAY)]==[10,17]

def test_single_date_never_starts_a_workout_or_changes_other_days():
    rows=[day(0),day(1)]
    assert select_assignment_days(rows,rows[0],PlanAssignmentRequest(scope='date',target_date=TODAY),TODAY)==[rows[0]]

def test_exact_type_filters_effort_and_missing_reference_position_is_rejected():
    rows=[day(0),day(1,micro_tag='hard'),day(2)]
    request=PlanAssignmentRequest(scope='all_similar_type_days',target_date=TODAY)
    assert [r.id for r in select_assignment_days(rows,rows[0],request,TODAY)]==[10,12]
    with pytest.raises(ValueError):
        select_assignment_days(rows,day(0,microcycle_day_number=None),PlanAssignmentRequest(scope='same_slot',target_date=TODAY),TODAY)

@pytest.mark.parametrize('changes',[dict(target_date=TODAY-timedelta(days=1)),dict(status='completed'),dict(is_rest_day=True)])
def test_unavailable_reference_cannot_be_assigned(changes):
    reference=day(0,**changes)
    with pytest.raises(ValueError):select_assignment_days([reference],reference,PlanAssignmentRequest(scope='date',target_date=reference.target_date),TODAY)

def test_preview_discloses_the_actual_affected_range_beyond_the_date_picker_window():
    rows=[day(0),day(2,is_rest_day=True),day(120),day(180,block_id=2)]
    result=describe_assignment(rows,rows[0],PlanAssignmentRequest(scope='all_similar_days',target_date=TODAY),TODAY)
    assert result['calendar_day_ids']==[10,130]
    assert result['assigned_count']==2
    assert result['last_date']==(TODAY+timedelta(days=120)).isoformat()
    assert result['schedule_end']==(TODAY+timedelta(days=120)).isoformat()
