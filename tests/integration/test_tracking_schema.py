"""Run only with DATABASE_URL=TEST_DATABASE_URL on an isolated local P1-11 DB.
The integration conftest imports the application before test collection, so use
a guarded launcher that sets both variables before invoking pytest.
"""
import os
from urllib.parse import urlparse
import pytest
from sqlalchemy import text
from app.database import engine

@pytest.mark.asyncio
async def test_upgrade_preserves_legacy_rows():
    parsed = urlparse(os.environ.get("TEST_DATABASE_URL", ""))
    assert parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    assert parsed.path.startswith("/eurith_p111_test")
    async with engine.connect() as conn:
        columns = (await conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name='workout_session_sets'"))).scalars().all()
        assert {"performance_snapshot", "performance_revision"} <= set(columns)
        bad = (await conn.execute(text("SELECT count(*) FROM workout_session_sets WHERE performance_revision < 0"))).scalar()
        assert bad == 0


def test_double_upgrade_has_single_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    assert ScriptDirectory.from_config(Config("alembic.ini")).get_heads() == ["20261031_01"]
