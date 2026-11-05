"""Exercise the actual endpoint with a DB boundary double; no DB connections."""
from datetime import date,datetime,timezone
from types import SimpleNamespace as S
import pytest
from fastapi import HTTPException
from api.schemas.plan import PlanAssignmentRequest

class Result:
    def __init__(self,rows):self.rows=rows
    def scalar_one_or_none(self):return self.rows[0] if self.rows else None
    def scalars(self):return self
    def first(self):return self.scalar_one_or_none()
    def all(self):return self.rows

class Database:
    def __init__(self,reference,active=None,owned=True):
        plan=S(id=42,day_tag='upper',future_replacement_plan_id=None)
        self.results=iter([[],[plan] if owned else [],[S(timezone='UTC')],[reference],[active] if active else []])
        self.committed=False
    async def execute(self,query):return Result(next(self.results))
    async def commit(self):self.committed=True
    def add(self,value):raise AssertionError('Assignment must not create a workout or any session rows')

def reference():return S(id=123,target_date=date(2099,1,1),day_tag='upper',micro_tag='medium',block_id=1,user_microcycle_id=2,microcycle_day_number=3,is_rest_day=False,is_blackout=False,status='planned',actual_workout_session_id=None,obligation_snapshot=None,plan_id=1,volume_adjustments=[{'old':'plan adjustment'}])

def endpoint():
    import firebase_admin
    if not firebase_admin._apps:firebase_admin.initialize_app(options={'projectId':'planning-unit-tests'})
    from api.routers.plans import assign_plan_to_calendar
    return assign_plan_to_calendar

@pytest.mark.asyncio
async def test_assignment_updates_calendar_only_and_clears_obsolete_adjustments():
    row=reference();db=Database(row)
    result=await endpoint()(42,PlanAssignmentRequest(scope='date',target_date=row.target_date),db,S(id=5))
    assert db.committed and row.plan_id==42 and row.volume_adjustments is None
    assert result['assigned_count']==1 and result['first_date']=='2099-01-01'

@pytest.mark.asyncio
async def test_active_session_blocks_its_intended_day_even_if_started_on_another_date():
    row=reference();db=Database(row,S(calendar_day_id=123,started_at=datetime.now(timezone.utc)))
    with pytest.raises(HTTPException) as error:
        await endpoint()(42,PlanAssignmentRequest(scope='date',target_date=row.target_date),db,S(id=5))
    assert error.value.status_code==409
    assert not db.committed and row.plan_id==1

@pytest.mark.asyncio
async def test_unowned_plan_returns_404_before_any_assignment():
    row=reference();db=Database(row,owned=False)
    with pytest.raises(HTTPException) as error:
        await endpoint()(42,PlanAssignmentRequest(scope='date',target_date=row.target_date),db,S(id=5))
    assert error.value.status_code==404
    assert not db.committed and row.plan_id==1

@pytest.mark.asyncio
async def test_assignment_rejects_a_scope_that_changed_since_the_user_previewed_it():
    row=reference();db=Database(row)
    request=PlanAssignmentRequest(scope='date',target_date=row.target_date,expected_calendar_day_ids=[999])
    with pytest.raises(HTTPException) as error:await endpoint()(42,request,db,S(id=5))
    assert error.value.status_code==409
    assert not db.committed and row.plan_id==1
