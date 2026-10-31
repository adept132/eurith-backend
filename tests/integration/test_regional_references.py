import asyncio
from datetime import datetime, timezone, timedelta
from uuid import UUID
import pytest
from sqlalchemy import select
from app.database import SessionLocal
from api.services.models import ExerciseLoadReference, AppUser
from api.services.fatigue.regional_repository import ReferenceContext, ReferenceCandidate, get_or_capture_reference

AT=datetime(2026,10,1,tzinfo=timezone.utc)

@pytest.mark.asyncio
async def test_fixed_reference_race_and_scope(test_user):
    context=ReferenceContext('default',111,'task11-carry')
    candidates=[ReferenceCandidate(48,UUID(int=2),AT),ReferenceCandidate(40,UUID(int=1),AT)]
    async def capture(items):
        async with SessionLocal() as db:
            value=await get_or_capture_reference(db,test_user.id,context,items)
            await db.commit()
            return value
    a,b=await asyncio.gather(capture(candidates),capture(list(reversed(candidates))))
    assert a==b and a.value_kg==40 and a.source_set_uuid==UUID(int=1)
    assert await capture([ReferenceCandidate(99,UUID(int=3),AT-timedelta(days=1))])==a
    async with SessionLocal() as db:
        assert await get_or_capture_reference(db,test_user.id,ReferenceContext('default',111,'other'),[ReferenceCandidate(0,UUID(int=4),AT)]) is None
        other=await get_or_capture_reference(db,test_user.id,ReferenceContext('default',111,'other'),candidates)
        version=await get_or_capture_reference(db,test_user.id,ReferenceContext('default',111,'task11-carry','future-v2'),candidates)
        assert other.physical_key=='other' and version.model_version=='future-v2'
        rows=list((await db.execute(select(ExerciseLoadReference).where(ExerciseLoadReference.owner==test_user.id))).scalars())
        assert len(rows)==3
        import uuid
        marker=uuid.uuid4().hex
        second=AppUser(firebase_uid='task11-'+marker,email=marker+'@example.invalid',display_name='Task11 scope')
        db.add(second)
        await db.flush()
        isolated=await get_or_capture_reference(db,second.id,context,[ReferenceCandidate(70,UUID(int=7),AT)])
        assert isolated.value_kg==70
        assert (await get_or_capture_reference(db,test_user.id,context,[])).value_kg==40
        await db.rollback()
