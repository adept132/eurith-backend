"""Add immutable tracking facts without backfilling historical meaning.

Release rollback disables new writes and retains these columns. Downgrade is
intended only for an empty development schema; PostgreSQL enum labels remain.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = "20261031_01"
down_revision = "20261015_02"
branch_labels = depends_on = None
FIELDS = (("exercises", "tracking_profile"), ("user_exercises", "tracking_profile"),
          ("workout_plan_exercises", "tracking_prescription"),
          ("workout_session_exercises", "tracking_defaults"),
          ("workout_session_sets", "performance_snapshot"))

def upgrade():
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE exercise_action_enum ADD VALUE IF NOT EXISTS 'hold'")
        op.execute("ALTER TYPE exercise_vector_enum ADD VALUE IF NOT EXISTS 'not_applicable'")
    op.add_column("exercises", sa.Column("catalog_key", sa.String(100), nullable=True))
    op.create_unique_constraint("uq_exercises_catalog_key", "exercises", ["catalog_key"])
    for table, field in FIELDS:
        op.add_column(table, sa.Column(field, JSONB(none_as_null=True), nullable=True))
    op.add_column("gym_profiles", sa.Column("implements", JSONB(), nullable=False, server_default="[]"))
    op.add_column("gym_profiles", sa.Column("equipment_counts", JSONB(), nullable=False, server_default="{}"))
    op.add_column("workout_session_sets", sa.Column("performance_revision", sa.BigInteger(), nullable=False, server_default="0"))
    op.create_check_constraint("ck_tracking_revision", "workout_session_sets", "performance_revision >= 0")
    op.create_check_constraint("ck_tracking_schema", "workout_session_sets", "performance_snapshot IS NULL OR (jsonb_typeof(performance_snapshot) = 'object' AND COALESCE(performance_snapshot->'schema_version' = '1'::jsonb, false))")
    # Existing FK indexes cover set -> session exercise -> dated session reads.
    op.execute("""CREATE TABLE exercise_load_references (
        id BIGSERIAL PRIMARY KEY, owner BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
        exercise_source VARCHAR(32) NOT NULL, exercise_id INTEGER NOT NULL,
        physical_key TEXT NOT NULL, model_version VARCHAR(64) NOT NULL,
        value_kg NUMERIC(12,4) NOT NULL, source VARCHAR(64) NOT NULL,
        source_set_uuid UUID, observed_at TIMESTAMPTZ NOT NULL,
        CONSTRAINT uq_exercise_load_reference_context UNIQUE(owner, exercise_source, exercise_id, physical_key, model_version),
        CONSTRAINT ck_exercise_load_reference_positive CHECK(value_kg > 0))""")

def downgrade():
    # Refuse loss of any newly persisted facts, including profiles/defaults.
    for table, field in FIELDS:
        if op.get_bind().execute(sa.text(f'SELECT EXISTS (SELECT 1 FROM {table} WHERE {field} IS NOT NULL)')).scalar():
            raise RuntimeError("P1-11 data present; disable writes instead of downgrade")
    for table in ("exercise_load_references", "gym_profiles"):
        if op.get_bind().execute(sa.text(f'SELECT EXISTS (SELECT 1 FROM {table})')).scalar():
            raise RuntimeError("Downgrade requires empty development schema")
    op.drop_constraint("uq_exercises_catalog_key", "exercises")
    op.drop_column("exercises", "catalog_key")
    op.drop_table("exercise_load_references")
    op.drop_constraint("ck_tracking_schema", "workout_session_sets")
    op.drop_constraint("ck_tracking_revision", "workout_session_sets")
    op.drop_column("workout_session_sets", "performance_revision")
    for table, field in reversed(FIELDS):
        op.drop_column(table, field)
    op.drop_column("gym_profiles", "equipment_counts")
    op.drop_column("gym_profiles", "implements")
