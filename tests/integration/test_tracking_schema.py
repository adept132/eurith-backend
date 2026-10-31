"""Dedicated local DB only. Run pytest --noconftest to avoid application startup."""
import asyncio
import os
import subprocess
import sys
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine


def sql(statement):
    url = os.environ["TEST_DATABASE_URL"]
    u = make_url(url)
    assert u.host in {"localhost", "127.0.0.1", "::1"}
    assert u.database == 'eurith_p111_test_task22_migrations'
    assert os.environ["DATABASE_URL"] == url
    async def run():
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                result = await conn.exec_driver_sql(statement)
                return result.fetchall() if result.returns_rows else None
        finally:
            await engine.dispose()
    return asyncio.run(run())


def migrate(*args):
    # Validate before Alembic can import connection configuration or connect.
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        raise ValueError("Explicit isolated test database required")
    u = make_url(url)
    if (u.host not in {"localhost", "127.0.0.1", "::1"}
            or u.database != 'eurith_p111_test_task22_migrations'
            or os.environ.get("DATABASE_URL") != url):
        raise ValueError("Explicit isolated local test database required")
    subprocess.run([sys.executable, "-m", "alembic", *args], check=True, capture_output=True)


def test_upgrade_preserves_legacy_rows():
    # Dedicated DB starts at old schema. Seed complete legacy graph using SQL.
    sql("INSERT INTO app_users (id, firebase_uid, email,is_active,email_verified) VALUES (991111, 'p111-migration-test', 'p111@example.invalid',true,false) ON CONFLICT DO NOTHING")
    sql("INSERT INTO exercises (id,name,category,main_muscle_group,secondary_muscle_groups,equipment_needed,difficulty,source) VALUES (991111,'p111 migration','strength','core','[]','[]','beginner','default') ON CONFLICT DO NOTHING")
    sql("INSERT INTO workout_sessions(id,app_user_id,source) VALUES (991111,991111,'free') ON CONFLICT DO NOTHING")
    sql("INSERT INTO workout_session_exercises(id,workout_session_id,exercise_id,order_index) VALUES (991111,991111,991111,0) ON CONFLICT DO NOTHING")
    sql("INSERT INTO workout_session_sets(id,workout_session_exercise_id,set_number,weight,reps,load_mode,shown_target_snapshot) VALUES (991111,991111,1,12.50,8,'stack','{\"goal_met\":null}') ON CONFLICT DO NOTHING")
    before = sql("SELECT weight,reps,load_mode,shown_target_snapshot::text FROM workout_session_sets WHERE id=991111")
    migrate("upgrade", "head")
    assert before == sql("SELECT weight,reps,load_mode,shown_target_snapshot::text FROM workout_session_sets WHERE id=991111")
    assert sql("SELECT performance_snapshot,performance_revision FROM workout_session_sets WHERE id=991111") == [(None,0)]
    sql("UPDATE exercises SET tracking_profile='{\"metric\":\"seconds\"}' WHERE id=991111")
    assert sql("SELECT reps,performance_snapshot FROM workout_session_sets WHERE id=991111") == [(8,None)]
    sql("UPDATE exercises SET tracking_profile=NULL WHERE id=991111")


def test_double_upgrade_has_single_head():
    migrate("upgrade", "head")
    migrate("upgrade", "head")
    assert sql("SELECT version_num FROM alembic_version") == [("20261031_05",)]


def test_constraints_and_retained_additive_schema():
    import pytest
    from sqlalchemy.exc import DBAPIError
    for payload in ["{}", '{"profile":{}}', '{"schema_version":null}', '{"schema_version":"1"}', '{"schema_version":2}', '[]']:
        with pytest.raises(DBAPIError):
            sql("UPDATE workout_session_sets SET performance_snapshot='" + payload + "'::jsonb WHERE id=991111")
    with pytest.raises(DBAPIError):
        sql("UPDATE workout_session_sets SET performance_revision=-1 WHERE id=991111")
    sql("DELETE FROM workout_session_sets WHERE id=991111")
    sql("DELETE FROM workout_session_exercises WHERE id=991111")
    sql("DELETE FROM workout_sessions WHERE id=991111")
    sql("DELETE FROM exercises WHERE id=991111")
    sql("DELETE FROM app_users WHERE id=991111")
    assert sql("SELECT data_type,is_nullable FROM information_schema.columns WHERE table_name='exercise_equipment_preferences' AND column_name='added_loads'") == [('jsonb','YES')]
    # Routines/finite scales explicitly retain their columns on rollback.
    # Production rollback disables writers; migration acceptance never performs
    # a fictitious downgrade/re-upgrade across those retained columns.
    migrate("upgrade", "head")
    assert sql("SELECT version_num FROM alembic_version") == [("20261031_05",)]


def test_migration_guard_prevents_subprocess(monkeypatch):
    import pytest
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: calls.append(args))
    for url in [None, "postgresql+asyncpg://localhost/ordinary", "postgresql+asyncpg://remote.invalid/eurith_p111_test_guard"]:
        if url is None:
            monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
        else:
            monkeypatch.setenv("TEST_DATABASE_URL", url)
        monkeypatch.setenv("DATABASE_URL", url or "postgresql+asyncpg://localhost/ordinary")
        with pytest.raises(ValueError):
            migrate("upgrade", "head")
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+asyncpg://localhost/eurith_p111_test_guard")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/ordinary")
    with pytest.raises(ValueError):
        migrate("upgrade", "head")
    assert calls == []
