from uuid import uuid4
import pytest
from sqlalchemy import text,select
from api.services.exercise_catalog_tracking import apply_tracking_catalog,load_tracking_catalog
from api.services.models import Exercise

pytestmark=pytest.mark.asyncio

async def test_catalog_insert_preserves_deployed_source_owner_check_and_idempotency(db):
    marker=uuid4().hex
    entry=load_tracking_catalog()[0].model_copy(update={'catalog_key':'release_guard_'+marker,'name':'Source guard '+marker,'aliases':(),'coverage_positions':('release_guard_'+marker,)})
    # The deployed legacy CHECK is absent from historical ORM-only test schemas.
    await db.execute(text("ALTER TABLE exercises ADD CONSTRAINT p111_release_test_source_owner CHECK ((source='default' AND app_user_id IS NULL) OR (source<>'default' AND app_user_id IS NOT NULL)) NOT VALID"))
    try:
        first=await apply_tracking_catalog(db,[entry],dry_run=False)
        assert not first.issues and first.created==[entry.catalog_key]
        row=await db.scalar(select(Exercise).where(Exercise.catalog_key==entry.catalog_key))
        assert row.source=='default' and row.app_user_id is None
        assert row.tracking_profile is not None
        repeated=await apply_tracking_catalog(db,[entry],dry_run=False)
        assert not repeated.issues and not repeated.created and not repeated.updated and repeated.unchanged==[entry.catalog_key]
    finally:
        # Test-only DDL and inserted catalog row are both transactionally removed.
        await db.rollback()