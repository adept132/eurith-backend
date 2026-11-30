import uuid
from datetime import datetime, UTC, date as date_type, time as time_type, date
from typing import Optional, List, Dict, Any
from sqlalchemy import (
    Column, Integer, String, ForeignKey, DateTime, Float, Boolean, Text,
    func, Index, BigInteger, UniqueConstraint, Time, Date, CheckConstraint, Numeric, Enum, UUID, CHAR, text
)
from sqlalchemy.dialects.postgresql import JSONB, ARRAY
from sqlalchemy.orm import relationship, declarative_base, mapped_column, Mapped

from api.services.day_template import DayTemplateType
from api.services.exercise_alias_identity import (
    NORMALIZED_EXTERNAL_NAME_MAX_CHARS,
    NORMALIZED_EXTERNAL_NAME_SHA256_HEX_CHARS,
)
from api.services.exercise_pattern_tags import ExerciseAction, ExerciseVector, ExerciseLaterality
from api.services.mesocycle_phase import MesocyclePhaseEnum
from api.services.scheduling import SchedulingMode, WorkoutStatus, MesocyclePhase

Base = declarative_base()


class AnalyticsState(Base):
    __tablename__ = 'analytics_states'
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), primary_key=True)
    rules_version: Mapped[str] = mapped_column(String(32), primary_key=True)
    source_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default='0')
    active_generation: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    active_revision: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    building_generation: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    building_revision: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default='pending', server_default='pending')
    cursor: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    __table_args__ = (
        Index('ix_analytics_states_status', 'status', 'updated_at'),
        CheckConstraint("status IN ('pending','rebuilding','ready','disabled')", name='ck_analytics_states_status'),
        CheckConstraint('source_revision >= 0 AND (active_revision IS NULL OR active_revision BETWEEN 0 AND source_revision) AND (building_revision IS NULL OR building_revision BETWEEN 0 AND source_revision)', name='ck_analytics_states_revisions'),
        CheckConstraint('(active_generation IS NULL) = (active_revision IS NULL) AND (building_generation IS NULL) = (building_revision IS NULL)', name='ck_analytics_states_generations'),
        CheckConstraint("status <> 'ready' OR (active_generation IS NOT NULL AND active_revision = source_revision)", name='ck_analytics_states_ready'),
    )


class AnalyticsRecordProjection(Base):
    __tablename__ = 'analytics_record_projections'
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False)
    exercise_id: Mapped[int] = mapped_column(Integer, ForeignKey('exercises.id', ondelete='CASCADE'), nullable=False)
    gym_scope: Mapped[str] = mapped_column(String(64), nullable=False)
    rules_version: Mapped[str] = mapped_column(String(32), nullable=False)
    generation: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    __table_args__ = (
        UniqueConstraint('app_user_id', 'exercise_id', 'gym_scope', 'rules_version', 'generation', name='uq_analytics_record_projection'),
        Index('ix_analytics_projection_generation', 'app_user_id', 'rules_version', 'generation'),
        Index('ix_analytics_projection_exercise', 'exercise_id'),
        CheckConstraint("gym_scope IN ('all','unknown') OR gym_scope ~ '^gym:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'", name='ck_analytics_projection_scope'),
    )


class AppReleaseLane(Base):
    """The CI target ledger for one platform and delivery channel."""

    __tablename__ = "app_release_lanes"

    platform: Mapped[str] = mapped_column(String(16), primary_key=True)
    channel: Mapped[str] = mapped_column(String(32), primary_key=True)
    expected_source_commit: Mapped[str] = mapped_column(CHAR(40), nullable=False)
    expected_ci_run_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint("platform = 'android'", name="ck_app_release_lanes_platform"),
        CheckConstraint(
            "channel IN ('production-direct', 'production-play')",
            name="ck_app_release_lanes_channel",
        ),
        CheckConstraint(
            "expected_source_commit::text ~ '^[0-9a-f]{40}$'",
            name="ck_app_release_lanes_expected_source_commit",
        ),
    )


class AppRelease(Base):
    """Immutable published-release metadata, including delivery-specific payloads."""

    __tablename__ = "app_releases"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    delivery_method: Mapped[str] = mapped_column(String(24), nullable=False)
    version_code: Mapped[int] = mapped_column(Integer, nullable=False)
    version_name: Mapped[str] = mapped_column(String(64), nullable=False)
    runtime_version: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    fingerprint: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    release_notes: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="published", server_default="published"
    )
    is_mandatory: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    min_supported_version_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    artifact_storage_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    artifact_sha256: Mapped[Optional[str]] = mapped_column(CHAR(64), nullable=True)
    artifact_size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    source_commit: Mapped[str] = mapped_column(CHAR(40), nullable=False)
    ci_run_id: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    eas_build_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    eas_update_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    eas_update_group_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    withdrawn_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    withdrawal_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    mandatory_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    artifact_deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_app_releases_idempotency_key"),
        UniqueConstraint("channel", "version_code", "eas_update_id", name="uq_app_releases_eas_update_id"),
        UniqueConstraint("channel", "version_code", "eas_update_group_id", name="uq_app_releases_eas_update_group_id"),
        CheckConstraint("platform = 'android'", name="ck_app_releases_platform"),
        CheckConstraint(
            "channel IN ('production-direct', 'production-play')",
            name="ck_app_releases_channel",
        ),
        CheckConstraint(
            "delivery_method IN ('direct_apk', 'eas_update', 'google_play')",
            name="ck_app_releases_delivery_method",
        ),
        CheckConstraint("version_code > 0", name="ck_app_releases_version_code_positive"),
        CheckConstraint(
            "version_name ~ '^(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)$'",
            name="ck_app_releases_version_name",
        ),
        CheckConstraint(
            "min_supported_version_code IS NULL OR min_supported_version_code <= version_code",
            name="ck_app_releases_min_supported_version",
        ),
        CheckConstraint(
            "artifact_sha256 IS NULL OR artifact_sha256::text ~ '^[0-9a-f]{64}$'",
            name="ck_app_releases_artifact_sha256",
        ),
        CheckConstraint(
            "source_commit::text ~ '^[0-9a-f]{40}$'",
            name="ck_app_releases_source_commit",
        ),
        CheckConstraint(
            "release_notes ? 'ru' AND release_notes ? 'en' "
            "AND jsonb_typeof(release_notes) = 'object' "
            "AND jsonb_typeof(release_notes->'ru') = 'string' "
            "AND btrim(release_notes->>'ru') <> '' "
            "AND jsonb_typeof(release_notes->'en') = 'string' "
            "AND btrim(release_notes->>'en') <> ''",
            name="ck_app_releases_release_notes",
        ),
        CheckConstraint(
            "(delivery_method = 'direct_apk' AND artifact_storage_key IS NOT NULL "
            "AND artifact_sha256 IS NOT NULL AND artifact_size_bytes > 0) OR "
            "(delivery_method = 'eas_update' AND eas_update_group_id IS NOT NULL "
            "AND runtime_version IS NOT NULL AND artifact_storage_key IS NULL) OR "
            "(delivery_method = 'google_play' AND artifact_storage_key IS NULL)",
            name="ck_app_releases_delivery_payload",
        ),
        CheckConstraint(
            "delivery_method = 'direct_apk' OR "
            "(artifact_sha256 IS NULL AND artifact_size_bytes IS NULL)",
            name="ck_app_releases_non_apk_artifact_fields",
        ),
        CheckConstraint(
            "delivery_method = 'eas_update' OR eas_update_id IS NULL",
            name="ck_app_releases_eas_update_id_delivery",
        ),
        CheckConstraint(
            "status IN ('published', 'withdrawn')",
            name="ck_app_releases_status",
        ),
        CheckConstraint(
            "(status = 'published' AND withdrawn_at IS NULL AND withdrawal_reason IS NULL) OR "
            "(status = 'withdrawn' AND withdrawn_at IS NOT NULL AND withdrawal_reason IS NOT NULL)",
            name="ck_app_releases_withdrawal_state",
        ),
        Index(
            "uq_app_releases_direct_version",
            "platform",
            "channel",
            "version_code",
            unique=True,
            postgresql_where=text("delivery_method = 'direct_apk'"),
        ),
        Index(
            "ix_app_releases_latest_published",
            "platform",
            "channel",
            text("version_code DESC"),
            text("published_at DESC"),
            postgresql_where=text("status = 'published'"),
        ),
    )


# --- ЯДРО ПОЛЬЗОВАТЕЛЕЙ ---

class AppUser(Base):
    __tablename__ = "app_users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    firebase_uid: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    display_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now())
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Заявка на удаление аккаунта. Пока стоит — доступ к API закрыт, но данные
    # ещё живы: у пользователя есть DELETION_GRACE_PERIOD, чтобы передумать.
    # Физическое удаление делает purge_user (см. api/services/account_service.py).
    deletion_requested_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    # Связи (One-to-One / One-to-Many)
    profile: Mapped[Optional["AppUserProfile"]] = relationship(
        "AppUserProfile", back_populates="user", uselist=False, cascade="all, delete-orphan"
    )

    # ИЗМЕНЕНИЕ: Теперь это One-to-Many (Журнал веса), uselist=True (по умолчанию для List)
    # Сортируем по умолчанию от свежего к старому
    anthropometry_history: Mapped[List["UserAnthropometry"]] = relationship(
        "UserAnthropometry", back_populates="app_user", cascade="all, delete-orphan",
        order_by="desc(UserAnthropometry.recorded_at)"
    )

    sessions: Mapped[List["WorkoutSession"]] = relationship("WorkoutSession", back_populates="app_user")
    routines: Mapped[List["WorkoutRoutine"]] = relationship(
        "WorkoutRoutine", back_populates="app_user", cascade="all, delete-orphan"
    )
    user_splits: Mapped[List["UserSplit"]] = relationship("UserSplit", back_populates="app_user")
    mesocycles: Mapped[List["AppUserMesocycle"]] = relationship(
        "AppUserMesocycle",
        back_populates="app_user"
    )

    goals: Mapped[List["UserGoal"]] = relationship("UserGoal", back_populates="app_user")
    records: Mapped[List["UserRecord"]] = relationship("UserRecord", back_populates="app_user")
    custom_exercises: Mapped[List["UserExercise"]] = relationship("UserExercise", back_populates="app_user")
    exercise_preferences: Mapped[List["UserExercisePreference"]] = relationship("UserExercisePreference",
                                                                                back_populates="app_user")
    generator_presets: Mapped[List["AdvancedGeneratorPreset"]] = relationship("AdvancedGeneratorPreset",
                                                                              back_populates="app_user")

    microcycles: Mapped[list["AppUserMicrocycle"]] = relationship("AppUserMicrocycle", back_populates="app_user",
                                                                  cascade="all, delete-orphan")


class AppUserProfile(Base):
    __tablename__ = 'app_user_profiles'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False,
                                             unique=True, index=True)

    username: Mapped[Optional[str]] = mapped_column(String(30), unique=True, index=True)
    bio: Mapped[Optional[str]] = mapped_column(String(150))
    avatar_url: Mapped[Optional[str]] = mapped_column(String(255))

    # Базовые данные (Виджет 1)
    gender: Mapped[Optional[str]] = mapped_column(String(20))  # Перенесли из антропометрии
    experience_level: Mapped[str] = mapped_column(String(20), default='beginner', server_default='beginner')
    training_frequency: Mapped[int] = mapped_column(Integer, default=3, server_default='3')  # Дней в неделю
    pro_mode_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default='false')

    # Тренировочный бюджет (Виджет 2)
    volume_budget: Mapped[dict] = mapped_column(JSONB, default=dict, server_default='{}')

    current_streak: Mapped[int] = mapped_column(default=0, server_default='0')
    longest_streak: Mapped[int] = mapped_column(default=0, server_default='0')
    total_workouts: Mapped[int] = mapped_column(default=0, server_default='0')
    microcycle_length: Mapped[int] = mapped_column(Integer, default=7, server_default='7')

    timezone: Mapped[str] = mapped_column(String(50), default='UTC', server_default='UTC')
    birth_date: Mapped[Optional[date_type]] = mapped_column(Date)
    birth_date_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    # Настройки и Ограничения (Виджет 3).
    # Внутри будет лежать: {"locations": ["gym"], "prehab_flags": ["lower_back"]}
    settings: Mapped[dict] = mapped_column(
        JSONB,
        default=lambda: {'units': 'kg', 'is_public': True, 'notifications': True, 'prehab_flags': [],
                         'locations': ['gym']},
        server_default='{}'
    )

    user: Mapped["AppUser"] = relationship("AppUser", back_populates="profile")


class SharedPhysicalGoal(Base):
    __tablename__ = "shared_physical_goals"
    __table_args__ = (CheckConstraint("revision > 0", name="ck_shared_physical_goals_revision"),)

    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), primary_key=True)
    title: Mapped[str | None] = mapped_column(String(120))
    revision: Mapped[int] = mapped_column(Integer)


class GymProfile(Base):
    """A user's saved gym and the equipment available there."""

    __tablename__ = "gym_profiles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    equipment: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    bars: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    collars: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    discs: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    steps: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    implements: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    equipment_counts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "uq_gym_profiles_owner_name",
            "app_user_id",
            "name",
            unique=True,
            postgresql_where=deleted_at.is_(None),
        ),
        CheckConstraint("revision > 0", name="ck_gym_profiles_revision_positive"),
    )


class GymExerciseSetup(Base):
    """An exercise's loading and availability setup in one saved gym."""

    __tablename__ = "gym_exercise_setups"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    gym_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("gym_profiles.id", ondelete="CASCADE"), nullable=False
    )
    exercise_source: Mapped[str] = mapped_column(String(10), nullable=False)
    exercise_id: Mapped[int] = mapped_column(Integer, nullable=False)
    load_mode: Mapped[str] = mapped_column(String(20), nullable=False)
    is_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    is_preferred: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    step_value: Mapped[float] = mapped_column(Numeric(10, 3), nullable=False)
    step_unit: Mapped[str] = mapped_column(String(12), nullable=False)
    loading_sides: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    base_weight: Mapped[Optional[float]] = mapped_column(Numeric(10, 3), nullable=True)
    weight_basis: Mapped[str] = mapped_column(String(32), nullable=False)
    load_values: Mapped[Optional[list]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # Optional inventory is a JSON array of {"weight": number, "count": integer}.
    plate_inventory: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("exercise_source IN ('global', 'user')", name="ck_gym_setups_exercise_source"),
        CheckConstraint("load_mode IN ('stack', 'plate_loaded')", name="ck_gym_setups_load_mode"),
        CheckConstraint("step_value > 0", name="ck_gym_setups_step_positive"),
        CheckConstraint("loading_sides IN (1, 2)", name="ck_gym_setups_loading_sides"),
        CheckConstraint("revision > 0", name="ck_gym_setups_revision_positive"),
        CheckConstraint("base_weight IS NULL OR base_weight >= 0", name="ck_gym_setups_base_weight_nonnegative"),
        CheckConstraint(
            "plate_inventory IS NULL OR (jsonb_typeof(plate_inventory) = 'array' "
            "AND NOT jsonb_path_exists(plate_inventory, '$[*].count ? (@ < 0)'))",
            name="ck_gym_setups_plate_counts_nonnegative",
        ),
        Index(
            "uq_gym_setups_active_mode",
            "gym_id", "exercise_source", "exercise_id", "load_mode",
            unique=True,
            postgresql_where=Column("deleted_at").is_(None),
        ),
    )


class ExerciseLoadPreference(Base):
    """A user's enabled and preferred loading modes for one exercise key."""

    __tablename__ = "exercise_load_preferences"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    exercise_source: Mapped[str] = mapped_column(String(10), nullable=False)
    exercise_id: Mapped[int] = mapped_column(Integer, nullable=False)
    enabled_modes: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    preferred_mode: Mapped[str] = mapped_column(String(20), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    __table_args__ = (
        UniqueConstraint(
            "app_user_id", "exercise_source", "exercise_id",
            name="uq_exercise_load_preferences_owner_exercise",
        ),
        CheckConstraint(
            "exercise_source IN ('global', 'user')", name="ck_exercise_load_preferences_source"
        ),
        CheckConstraint(
            "jsonb_typeof(enabled_modes) = 'array' AND jsonb_array_length(enabled_modes) > 0 "
            "AND enabled_modes <@ '[\"stack\", \"plate_loaded\"]'::jsonb",
            name="ck_exercise_load_preferences_enabled_modes",
        ),
        CheckConstraint(
            "preferred_mode IN ('stack', 'plate_loaded') "
            "AND enabled_modes @> jsonb_build_array(preferred_mode)",
            name="ck_exercise_load_preferences_preferred_mode",
        ),
        CheckConstraint("revision > 0", name="ck_exercise_load_preferences_revision_positive"),
    )


class ExerciseWarmupPreference(Base):
    """Owner/source scoped per-exercise warmup overrides."""

    __tablename__ = "exercise_warmup_preferences"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    exercise_source: Mapped[str] = mapped_column(String(10), nullable=False)
    exercise_id: Mapped[int] = mapped_column(Integer, nullable=False)
    override: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    __table_args__ = (
        UniqueConstraint(
            "app_user_id", "exercise_source", "exercise_id",
            name="uq_exercise_warmup_preferences_owner_exercise",
        ),
        CheckConstraint("exercise_source IN ('global', 'user')", name="ck_exercise_warmup_preferences_source"),
        CheckConstraint("exercise_id > 0", name="ck_exercise_warmup_preferences_exercise_positive"),
        CheckConstraint("jsonb_typeof(override) = 'object'", name="ck_exercise_warmup_preferences_override_object"),
        CheckConstraint("revision > 0", name="ck_exercise_warmup_preferences_revision_positive"),
    )


class ExerciseEquipmentPreference(Base):
    """An owner's equipment choices for a gym/exercise/loading context."""

    __tablename__ = "exercise_equipment_preferences"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    gym_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("gym_profiles.id", ondelete="CASCADE"), nullable=False
    )
    exercise_source: Mapped[str] = mapped_column(String(10), nullable=False)
    exercise_id: Mapped[int] = mapped_column(Integer, nullable=False)
    context_key: Mapped[str] = mapped_column(String(512), nullable=False)
    added_loads: Mapped[Optional[list]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    selected_bar: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # Collar identity belongs to a JSON inventory, not a relational foreign key.
    # Keeping the choice after removal lets callers require explicit re-selection.
    selected_collar_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    __table_args__ = (
        UniqueConstraint("app_user_id", "gym_id", "exercise_source", "exercise_id", "context_key",
                         name="uq_equipment_preferences_owner_context"),
        CheckConstraint("exercise_source IN ('global', 'user')", name="ck_equipment_preferences_source"),
        CheckConstraint("exercise_id > 0", name="ck_equipment_preferences_exercise_positive"),
        CheckConstraint("length(btrim(context_key)) > 0", name="ck_equipment_preferences_context_nonempty"),
        CheckConstraint("selected_bar IS NULL OR jsonb_typeof(selected_bar) = 'object'",
                        name="ck_equipment_preferences_bar_object"),
        CheckConstraint("revision > 0", name="ck_equipment_preferences_revision_positive"),
    )


# --- СПРАВОЧНИК УПРАЖНЕНИЙ ---

class Exercise(Base):
    __tablename__ = 'exercises'
    catalog_key: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, unique=True)
    tracking_profile: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True, nullable=False)
    category: Mapped[str] = mapped_column(String(50), nullable=False)
    fatigue_tier: Mapped[int] = mapped_column(Integer, default=2, server_default='2', nullable=False)
    main_muscle_group: Mapped[str] = mapped_column(String(100), nullable=False)
    secondary_muscle_groups: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    equipment_needed: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    difficulty: Mapped[str] = mapped_column(String(20), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(20), default='default')
    # Идемпотентный ключ offline-создания кастомного упражнения (дедуп повтора).
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    app_user_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=True,
        index=True
    )
    video_url: Mapped[Optional[str]] = mapped_column(String(500))

    # Относительные пути к изображениям техники (из free-exercise-db), например
    # ["exercises/12/0.jpg", "exercises/12/1.jpg"]. Абсолютный URL собирает роутер
    # из request.base_url + /media/. Пустой список — картинок нет.
    image_urls: Mapped[list] = mapped_column(JSONB, default=list, server_default='[]')
    # True, когда картинка взята у «родственника» (другое оборудование, то же
    # движение) — техника лишь примерная. Фронт показывает предупреждение и блюр.
    image_approx: Mapped[bool] = mapped_column(Boolean, default=False, server_default='false')

    # --- НОВЫЕ ПОЛЯ КЛАССИФИКАЦИИ ---
    action: Mapped[ExerciseAction] = mapped_column(
        Enum(ExerciseAction, name="exercise_action_enum"),
        default=ExerciseAction.unknown,
        server_default="unknown"
    )
    vector: Mapped[ExerciseVector] = mapped_column(
        Enum(ExerciseVector, name="exercise_vector_enum"),
        default=ExerciseVector.unknown,
        server_default="unknown"
    )
    laterality: Mapped[ExerciseLaterality] = mapped_column(
        Enum(ExerciseLaterality, name="exercise_laterality_enum"),
        default=ExerciseLaterality.unknown,
        server_default="unknown"
    )
    # ---------------------------------

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    user_preferences: Mapped[List["UserExercisePreference"]] = relationship(
        "UserExercisePreference", back_populates="exercise", cascade="all, delete-orphan"
    )
    session_exercises: Mapped[List["WorkoutSessionExercise"]] = relationship(
        "WorkoutSessionExercise", back_populates="exercise"
    )

    __table_args__ = (Index('ix_exercises_name_lower', func.lower(name)),)


class UserSplit(Base):
    """
    Активный мезоцикл пользователя.
    Связывает конкретного юзера с абстрактным шаблоном (чертежом) сплита.
    """
    __tablename__ = 'user_splits'

    # Можно оставить Integer, если так удобнее для старых связей,
    # но лучше перевести на UUID для единообразия новых таблиц. Оставим пока Integer.
    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete="CASCADE"), nullable=False)

    # ССЫЛАЕМСЯ НА НОВЫЙ ЧЕРТЕЖ (Blueprint)
    blueprint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey('split_blueprints.id', ondelete="CASCADE")
    )

    # Настройки и прогресс конкретного пользователя по этому чертежу
    selected_plans: Mapped[dict] = mapped_column(JSONB, default=dict)
    start_date: Mapped[datetime] = mapped_column(server_default=func.now())
    is_active: Mapped[bool] = mapped_column(default=True)

    # Бесконечная лента (Rolling Schedule). От 1 до blueprint.length_days
    current_day: Mapped[int] = mapped_column(default=1)
    last_trained_date: Mapped[Optional[datetime]] = mapped_column()

    # Связи
    app_user: Mapped["AppUser"] = relationship("AppUser", back_populates="user_splits")
    blueprint: Mapped["SplitBlueprint"] = relationship("SplitBlueprint")


# --- ПЕРИОДИЗАЦИЯ ---

class Mesocycle(Base):
    __tablename__ = "mesocycles"

    # 1. ТЕПЕРЬ ТУТ UUID
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    # 2. ПРИВЯЗКА К АВТОРУ (NULL означает, что это системный/глобальный шаблон)
    author_id: Mapped[Optional[int]] = mapped_column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"),
                                                     nullable=True)

    name: Mapped[str] = mapped_column(String(120), nullable=False)

    # 3. УБРАЛИ ГЛОБАЛЬНЫЙ UNIQUE ОТСЮДА
    code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    phases_in_cycle: Mapped[int] = mapped_column(nullable=False)

    phases: Mapped[List["MesocyclePhase"]] = relationship(
        "MesocyclePhase",
        back_populates="mesocycle",
        cascade="all, delete-orphan",
        order_by="MesocyclePhase.phase_number"
    )

    __table_args__ = (
        # 4. Уникальность: у одного юзера не может быть двух стратегий с одинаковым кодом
        UniqueConstraint("author_id", "code", name="uq_mesocycle_author_code"),
        CheckConstraint("phases_in_cycle > 0", name="ck_mesocycles_phases_positive"),
    )


class MesocyclePhase(Base):
    __tablename__ = "mesocycle_phases"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    # ТУТ ТОЖЕ МЕНЯЕМ ТИП НА UUID, чтобы связь работала
    mesocycle_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("mesocycles.id", ondelete="CASCADE"),
                                                    nullable=False, index=True)

    phase_number: Mapped[int] = mapped_column(nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    effort_tier: Mapped[str] = mapped_column(String(20), nullable=False)

    mesocycle: Mapped["Mesocycle"] = relationship("Mesocycle", back_populates="phases")


class AppUserMesocycle(Base):
    __tablename__ = "app_user_mesocycles"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False,
                                             index=True)

    # ТУТ ТОЖЕ МЕНЯЕМ ТИП НА UUID
    mesocycle_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("mesocycles.id", ondelete="CASCADE"),
                                                    nullable=False)

    is_active: Mapped[bool] = mapped_column(default=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    microcycle_length: Mapped[int] = mapped_column(Integer, nullable=False)
    current_phase: Mapped[int] = mapped_column(Integer, nullable=True)

    app_user: Mapped["AppUser"] = relationship("AppUser", back_populates="mesocycles")
    mesocycle: Mapped["Mesocycle"] = relationship("Mesocycle")

# --- МОБИЛЬНЫЕ СЕССИИ (ЛОГИ) ---

class WorkoutSession(Base):
    replacement_operations: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    execution_state: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    __tablename__ = "workout_sessions"
    circuit_blocks: Mapped[Optional[list[dict]]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    circuit_attempts: Mapped[Optional[list[dict]]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    analytics_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Клиентский идемпотентный ключ для offline-синхронизации (см. /sync/workouts).
    # Nullable нужен для совместимости с legacy-строками; ненулевые ключи
    # уникальны в рамках пользователя на уровне базы данных.
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # Счётчик успешных синхронизаций — основа оптимистичной блокировки: клиент шлёт
    # base_version, сервер при расхождении отвечает 409 с актуальным состоянием.
    # Отдельно от updated_at намеренно: func.now() в Postgres — время начала
    # транзакции, у двух конкурентных записей оно может совпасть.
    sync_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False,
                                             index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)  # free | split_day | plan
    status: Mapped[str] = mapped_column(String(32), default="active", server_default="active")
    plan_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("workout_plans.id", ondelete="SET NULL"), nullable=True)
    routine_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("workout_routines.id", ondelete="SET NULL"), nullable=True
    )
    split_day_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey('split_day_slots.id', ondelete="SET NULL"),
        nullable=True
    )
    app_user_mesocycle_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("app_user_mesocycles.id", ondelete="SET NULL")
    )
    # P0-08: снимок фаз живёт в блоке, поэтому резолв effort_tier идёт через него.
    training_block_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("training_blocks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # P0-09: плановый день, к которому сессия ОТНОСИТСЯ по намерению
    # пользователя. Фиксируется при старте, когда намерение достоверно
    # известно. Обратная ссылка UserCalendarDay.actual_workout_session_id —
    # это ФАКТ, проставляемый при завершении; поля значат разное и нужны оба.
    calendar_day_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("user_calendar.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    mesocycle_phase: Mapped[Optional[int]] = mapped_column()
    app_user_microcycle_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("app_user_microcycles.id",
                                                                                      ondelete="SET NULL"),
                                                                  nullable=True)
    # Nullable to preserve legacy sessions; snapshots remain usable if a gym is archived or removed.
    gym_profile_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    band_availability_overrides: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    gym_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    volume_targets = Column(JSONB, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text)

    # Субъективная тяжесть всей сессии по шкале Борга CR10 (0-10).
    # Самый универсальный измеритель внутренней нагрузки: работает для любой
    # модальности и нужен, чтобы позже свести зал с кардио в одну шкалу.
    session_rpe: Mapped[Optional[float]] = mapped_column(nullable=True)
    session_rpe_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # --- Импорт истории из CSV ---
    # ВАЖНО: source не расширяем значением 'import' — на него навешен
    # CheckConstraint (см. __table_args__), а init_db обновляет только
    # таблицы/колонки и НЕ трогает существующие констрейнты. Провенанс
    # импорта держим в отдельных полях, source остаётся 'free'.
    import_source: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    # Детерминированный ключ тренировки в файле — по нему отсекаем повторный
    # импорт того же файла (проверка на уровне приложения: ALTER ADD COLUMN
    # не создаёт индексов, при росте объёмов индекс добавить вручную).
    import_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    # Ручные исправления истории имеют собственную ревизию, не связанную с
    # транспортной версией офлайн-синхронизации.
    entry_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="live", server_default="live"
    )
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    edited_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    history_request_fingerprint: Mapped[Optional[str]] = mapped_column(String(64))

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    paused_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    paused_duration_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    app_user: Mapped["AppUser"] = relationship("AppUser", back_populates="sessions")
    exercises: Mapped[List["WorkoutSessionExercise"]] = relationship("WorkoutSessionExercise",
                                                                     back_populates="workout_session",
                                                                     cascade="all, delete-orphan",
                                                                     order_by="WorkoutSessionExercise.order_index")

    sync_child_tombstones: Mapped[List["SyncTombstone"]] = relationship(
        "SyncTombstone", lazy="selectin", cascade="all, delete-orphan", passive_deletes=True,
    )

    @property
    def child_tombstones(self):
        markers = self.__dict__.get("sync_child_tombstones", [])
        return {
            "sets": [row for row in markers if row.entity_type == "workout_set"],
            "exercises": [row for row in markers if row.entity_type == "workout_exercise"],
        }

    __table_args__ = (
        UniqueConstraint(
            "app_user_id",
            "client_uuid",
            name="uq_workout_sessions_user_client_uuid",
        ),
        CheckConstraint("source IN ('free', 'split_day', 'plan')", name="ck_workout_sessions_source"),
        CheckConstraint(
            "status IN ('active', 'paused', 'finished')",
            name="ck_workout_sessions_status",
        ),
        CheckConstraint(
            "entry_mode IN ('live', 'manual', 'screenshot_import')",
            name="ck_workout_sessions_entry_mode",
        ),
    )


class WorkoutSessionExercise(Base):
    skip_remaining: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    replacement_context: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    source_plan_exercise_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    execution_state: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    __tablename__ = "workout_session_exercises"
    tracking_defaults: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    analytics_load_defaults: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Клиентский идемпотентный ключ для offline-синхронизации (см. /sync/workouts).
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    workout_session_id: Mapped[int] = mapped_column(ForeignKey("workout_sessions.id", ondelete="CASCADE"),
                                                    nullable=False, index=True)
    exercise_id: Mapped[int] = mapped_column(ForeignKey("exercises.id", ondelete="RESTRICT"), nullable=False,
                                             index=True)
    order_index: Mapped[int] = mapped_column(nullable=False)
    superset_group: Mapped[Optional[str]] = mapped_column(String(64))
    recommended_rir: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Предписанный вес. Вместе с фактическими подходами даёт объективную
    # целевую переменную «предписано против сделано» — она понадобится для
    # персонализации tau и профилей раздачи (a_sys/a_mus). В отличие от
    # субъективного опросника, она не страдает циркулярностью.
    recommended_weight: Mapped[Optional[float]] = mapped_column(
        Numeric(8, 2), nullable=True
    )
    recommended_rep_min: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    recommended_rep_max: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Поподходное предписание движка прогрессии (P0-06). Write-once: непустое
    # значение не переписывается ни пересчётом, ни merge при синхронизации —
    # иначе evaluate() сравнит факт с целью, которой пользователь не видел.
    prescription: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    # P0-11: что показывалось пользователю ПО ФАКТУ, после внутрисессионной
    # петли. В отличие от prescription (write-once — «что обещали на
    # старте») перезаписывается после каждого завершённого подхода.
    # Разделение обязательно: evaluate() должен сравнивать факт с целью,
    # которую человек видел, а write-once не даёт эту цель обновить.
    live_prescription: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    active_load_mode: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    active_setup_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    warmup_group: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    target_sets: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    workout_session: Mapped["WorkoutSession"] = relationship("WorkoutSession", back_populates="exercises")
    sets: Mapped[List["WorkoutSessionSet"]] = relationship("WorkoutSessionSet",
                                                           back_populates="workout_session_exercise",
                                                           cascade="all, delete-orphan",
                                                           order_by="WorkoutSessionSet.set_number")
    exercise: Mapped["Exercise"] = relationship("Exercise")


class WorkoutCarryOver(Base):
    """Auditable carry-over proposal for one unfinished session exercise."""

    __tablename__ = "workout_carry_overs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_session_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("workout_sessions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_exercise_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("workout_session_exercises.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_exercise_name: Mapped[str] = mapped_column(String(255), nullable=False)
    requested_sets: Mapped[int] = mapped_column(Integer, nullable=False)
    placed_sets: Mapped[int] = mapped_column(Integer, nullable=False)
    discarded_sets: Mapped[int] = mapped_column(Integer, nullable=False)
    placements: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    discarded: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    microcycle_end: Mapped[date] = mapped_column(Date, nullable=False)
    preview_token: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="draft", server_default="draft"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    applied_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint(
            "app_user_id",
            "source_session_id",
            "source_exercise_id",
            name="uq_workout_carry_over_source",
        ),
        UniqueConstraint(
            "app_user_id",
            "idempotency_key",
            name="uq_workout_carry_over_user_idempotency",
        ),
        CheckConstraint(
            "requested_sets >= 0", name="ck_workout_carry_over_requested_sets"
        ),
        CheckConstraint(
            "placed_sets >= 0", name="ck_workout_carry_over_placed_sets"
        ),
        CheckConstraint(
            "discarded_sets >= 0", name="ck_workout_carry_over_discarded_sets"
        ),
        CheckConstraint(
            "requested_sets = placed_sets + discarded_sets",
            name="ck_workout_carry_over_counts_consistent",
        ),
        CheckConstraint(
            "status IN ('draft', 'applied', 'dismissed', 'expired')",
            name="ck_workout_carry_over_status",
        ),
    )


class WorkoutSessionSet(Base):
    __tablename__ = "workout_session_sets"
    circuit_attempt_id: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    circuit_fact: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    performance_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    performance_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    analytics_load_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    anomaly_review: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Клиентский идемпотентный ключ для offline-синхронизации (см. /sync/workouts).
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    workout_session_exercise_id: Mapped[int] = mapped_column(
        ForeignKey("workout_session_exercises.id", ondelete="CASCADE"), nullable=False, index=True)
    set_number: Mapped[int] = mapped_column(nullable=False)
    set_type: Mapped[str] = mapped_column(String(32), default="normal",
                                          server_default="normal")  # normal | warmup | drop
    weight: Mapped[Optional[float]] = mapped_column(Numeric(8, 2))
    reps: Mapped[Optional[int]] = mapped_column()
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    effort_level: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    is_completed: Mapped[bool] = mapped_column(default=True, server_default="true")
    # P1-14: подход на максимум повторов. Ортогонально set_type намеренно:
    # set_type описывает РОЛЬ подхода (разминка / рабочий / дроп), а это —
    # его РЕЖИМ, и дроп-подход тоже бывает до максимума. Значение 'amrap'
    # в set_type прошло бы молча сквозь фильтры set_type == 'normal' по
    # всему проекту, и max-reps-подход выпал бы из расчёта рекордов —
    # ровно наоборот тому, зачем флаг вводится.
    is_max_reps: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Подход с неправдоподобными значениями. Остаётся видимым в истории, но
    # исключается из автопрогрессии, прогноза, бюджета объёма и усталостной
    # модели — один жим «500 кг» иначе отравляет аналитику на месяц вперёд.
    is_anomalous: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    load_mode: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    gym_profile_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    setup_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    load_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    shown_target_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    warmup_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    parent_set_id: Mapped[Optional[int]] = mapped_column(ForeignKey("workout_session_sets.id", ondelete="SET NULL"))
    superset_round: Mapped[Optional[int]] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


    workout_session_exercise: Mapped["WorkoutSessionExercise"] = relationship("WorkoutSessionExercise",
                                                                              back_populates="sets")
    parent_set: Mapped[Optional["WorkoutSessionSet"]] = relationship("WorkoutSessionSet",
                                                                     remote_side="WorkoutSessionSet.id")

    __table_args__ = (
        CheckConstraint("performance_revision >= 0", name="ck_tracking_revision"),
        CheckConstraint("performance_snapshot IS NULL OR (jsonb_typeof(performance_snapshot) = 'object' AND COALESCE(performance_snapshot->'schema_version' = '1'::jsonb, false))", name="ck_tracking_schema"),
        CheckConstraint("set_number > 0", name="ck_workout_session_sets_set_number_positive"),
        CheckConstraint("set_type IN ('normal', 'warmup', 'drop')", name="ck_workout_session_sets_set_type"),
    )


class WorkoutRecalculationOperation(Base):
    """Устойчивый пересчёт после каждой ревизии исторической тренировки."""

    __tablename__ = "workout_recalculation_operations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workout_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("workout_sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    exercise_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("workout_id", "revision", name="uq_workout_recalculation_revision"),
        CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed')",
            name="ck_workout_recalculation_status",
        ),
        CheckConstraint("revision >= 0", name="ck_workout_recalculation_revision"),
        CheckConstraint("attempts >= 0", name="ck_workout_recalculation_attempts"),
    )


class SyncTombstone(Base):
    """Надгробие удалённой сущности — чтобы удаление доехало до других устройств.

    Хард-delete не оставляет следа, и дельта-выборка GET /sync/changes не смогла бы
    сообщить второму устройству, что тренировку удалили. Отдельная таблица вместо
    soft-delete выбрана осознанно: WorkoutSession селектится в ~20 местах, и
    добавление "deleted_at IS NULL" во все запросы — несоразмерный риск.
    """
    __tablename__ = "sync_tombstones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    workout_session_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("workout_sessions.id", ondelete="CASCADE"), nullable=True, index=True
    )
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)  # workout
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    server_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )


# --- ДАННЫЕ ПОЛЬЗОВАТЕЛЯ ---

class ExerciseImportAlias(Base):
    """Запоминает, как внешнее имя упражнения (например, англоязычное
    'Bench Press (Barbell)' из Strong) легло на наше упражнение.

    Нужна, чтобы повторный импорт не переспрашивал пользователя то, что он
    уже сопоставил руками.
    """
    __tablename__ = "exercise_import_aliases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="strong", server_default="strong"
    )
    # Исходное имя хранится для повторного импорта и показа пользователю.
    external_name: Mapped[str] = mapped_column(String(200), nullable=False)
    normalized_external_name: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_external_name_sha256: Mapped[str] = mapped_column(
        String(NORMALIZED_EXTERNAL_NAME_SHA256_HEX_CHARS), nullable=False
    )
    exercise_id: Mapped[int] = mapped_column(
        ForeignKey("exercises.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    exercise: Mapped["Exercise"] = relationship("Exercise", lazy="noload")

    __table_args__ = (
        UniqueConstraint(
            "app_user_id", "source", "normalized_external_name_sha256",
            name="uq_exercise_import_alias_user_source_name",
        ),
        CheckConstraint(
            "source IN ('strong', 'hevy', 'fitbod', 'table', 'notes')",
            name="ck_exercise_import_alias_source",
        ),
        CheckConstraint(
            "char_length(normalized_external_name) <= "
            f"{NORMALIZED_EXTERNAL_NAME_MAX_CHARS}",
            name="ck_exercise_import_alias_normalized_length",
        ),
    )


class UserExercise(Base):
    __tablename__ = 'user_exercises'
    tracking_profile: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False,
                                             index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(50), default='strength')
    main_muscle_group: Mapped[str] = mapped_column(String(100), default='unknown')
    secondary_muscle_groups: Mapped[list] = mapped_column(JSONB, default=list)
    equipment_needed: Mapped[list] = mapped_column(JSONB, default=list)
    description: Mapped[Optional[str]] = mapped_column(Text)
    is_public: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    app_user: Mapped["AppUser"] = relationship("AppUser", back_populates="custom_exercises")
    user_preferences: Mapped[List["UserExercisePreference"]] = relationship("UserExercisePreference",
                                                                            back_populates="user_exercise",
                                                                            cascade="all, delete-orphan")

    __table_args__ = (
        Index('ix_user_exercises_user_name', app_user_id, func.lower(name)),
        Index('ix_user_exercises_name_lower', func.lower(name)),
    )


class UserAnthropometry(Base):
    __tablename__ = 'user_anthropometry'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    # ИЗМЕНЕНИЕ: Убрали unique=True, так как записей у одного юзера будет много
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False,
                                             index=True)

    # ИЗМЕНЕНИЕ: Журналирование вместо обновления (Append-Only)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    birth_date: Mapped[Optional[date_type]] = mapped_column(Date)
    height: Mapped[Optional[float]] = mapped_column()
    weight: Mapped[Optional[float]] = mapped_column()
    body_fat: Mapped[Optional[float]] = mapped_column()  # % жира
    activity_level: Mapped[Optional[str]] = mapped_column()
    # Идемпотентный ключ offline-записи (дедуп повторной отправки одного замера).
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # A carried snapshot value is distinct from a new shared weigh-in.
    explicit_weight: Mapped[bool | None] = mapped_column(Boolean)
    observation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    measured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    measured_timezone: Mapped[str | None] = mapped_column(String(64))
    source_app: Mapped[str | None] = mapped_column(String(16))

    # Локальная дата ввода и метрики, действительно указанные пользователем.
    measured_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    submitted_fields: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    # updated_at больше не нужен, так как мы не обновляем эту строку, а пишем новую

    app_user: Mapped["AppUser"] = relationship("AppUser", back_populates="anthropometry_history")


class BodyMeasurement(Base):
    """Замер-обхват (талия/грудь/бёдра/рука/бедро). Журнал (append-only): один
    ключ метрики — много записей во времени, для графиков и целей по замерам.
    Вес и % жира живут в UserAnthropometry (там же рост для ИМТ)."""
    __tablename__ = 'body_measurements'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False, index=True
    )
    metric_key: Mapped[str] = mapped_column(String(30), nullable=False)  # waist|chest|hips|arm|thigh|...
    value: Mapped[float] = mapped_column(nullable=False)  # см
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    measured_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # Идемпотентный ключ offline-записи (дедуп повторной отправки одного замера).
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)


class BodyProgressPhoto(Base):
    """Private metadata; image bytes live on a non-public persistent server volume."""

    __tablename__ = "body_progress_photos"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False
    )
    taken_on: Mapped[date] = mapped_column(Date, nullable=False)
    angle: Mapped[str] = mapped_column(String(20), nullable=False, default="unspecified")
    storage_key: Mapped[str] = mapped_column(String(160), nullable=False)
    thumbnail_key: Mapped[str] = mapped_column(String(160), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(32), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("app_user_id", "client_uuid", name="uq_body_photos_user_client_uuid"),
        Index("ix_body_photos_user_date", "app_user_id", "taken_on", "created_at"),
        CheckConstraint("angle IN ('front', 'side', 'back', 'unspecified')", name="ck_body_photos_angle"),
        CheckConstraint("state IN ('active', 'deleting')", name="ck_body_photos_state"),
    )

class UserObservation(Base):
    """Append-only журнал размеченных наблюдений для будущей персонализации.

    Сейчас таблица пустая и ничем не заполняется: смысл в том, чтобы схема
    была готова к моменту, когда появится утренний чек-ин и логирование
    конфаундеров. Разметку за прошедшие месяцы задним числом не собрать —
    код ретрофитится, история нет.

    sRPE сюда НЕ дублируется: он строго привязан к сессии и живёт в
    WorkoutSession.session_rpe, откуда участвует в sync-снапшоте.
    """
    __tablename__ = 'user_observations'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False, index=True
    )
    # morning_readiness | soreness | sleep | stress | hrv | ...
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    value: Mapped[float] = mapped_column(nullable=False)
    # Свободный уточнитель: для soreness — мышечная группа, для hrv — устройство.
    subject: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default='manual', server_default='manual')
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    # Идемпотентный ключ offline-записи.
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)


class UserGoal(Base):
    __tablename__ = 'user_goals'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Идемпотентный ключ offline-создания (дедуп повторной отправки).
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False)
    # strength | bodyweight | body_fat | measurement | frequency
    goal_type: Mapped[str] = mapped_column(String(50), nullable=False)
    target_value: Mapped[float] = mapped_column(nullable=False)
    unit: Mapped[Optional[str]] = mapped_column(String(20))
    exercise_id: Mapped[Optional[int]] = mapped_column(ForeignKey('exercises.id', ondelete='SET NULL'))
    # Для силовых целей: целевое число повторов (target_value = целевой вес).
    target_reps: Mapped[Optional[int]] = mapped_column(Integer)
    # Для целей-замеров: ключ метрики (waist/chest/...). Задел под Этап 3.
    metric_key: Mapped[Optional[str]] = mapped_column(String(30))
    deadline: Mapped[Optional[date_type]] = mapped_column(Date)
    is_completed: Mapped[bool] = mapped_column(default=False, server_default='false')
    # P0-12: ведущая цель — та, которую обслуживает автопилот. Одна на
    # пользователя; уникальность держит частичный индекс
    # uq_user_goals_primary (app/database.py, _SYNC_INDEXES): init_db не
    # создаёт ограничений для ALTER-колонок.
    is_primary: Mapped[bool] = mapped_column(default=False, server_default='false')
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    app_user: Mapped["AppUser"] = relationship('AppUser', back_populates='goals')
    exercise: Mapped[Optional["Exercise"]] = relationship('Exercise')
    progress_history: Mapped[List["GoalProgress"]] = relationship('GoalProgress', back_populates='goal',
                                                                  cascade='all, delete-orphan')


class GoalProgress(Base):
    __tablename__ = 'goal_progress'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    goal_id: Mapped[int] = mapped_column(ForeignKey('user_goals.id'), nullable=False, index=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False,
                                             index=True)
    value: Mapped[float] = mapped_column(nullable=False)
    progress_percentage: Mapped[float] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    goal: Mapped["UserGoal"] = relationship('UserGoal', back_populates='progress_history')


class UserRecord(Base):
    __tablename__ = 'user_records'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False)
    exercise_id: Mapped[Optional[int]] = mapped_column(ForeignKey('exercises.id', ondelete='CASCADE'))
    user_exercise_id: Mapped[Optional[int]] = mapped_column(ForeignKey('user_exercises.id', ondelete='CASCADE'))
    exercise_name: Mapped[str] = mapped_column(String(200), nullable=False)
    record_type: Mapped[str] = mapped_column(nullable=False)  # max_weight, max_reps
    value: Mapped[float] = mapped_column(nullable=False)
    date_achieved: Mapped[date_type] = mapped_column(Date, default=lambda: datetime.now(UTC).date())

    app_user: Mapped["AppUser"] = relationship("AppUser", back_populates="records")
    exercise: Mapped[Optional["Exercise"]] = relationship("Exercise")
    user_exercise: Mapped[Optional["UserExercise"]] = relationship("UserExercise")


class UserExercisePreference(Base):
    __tablename__ = 'user_exercise_preferences'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False,
                                             index=True)
    exercise_id: Mapped[Optional[int]] = mapped_column(ForeignKey('exercises.id'))
    user_exercise_id: Mapped[Optional[int]] = mapped_column(ForeignKey('user_exercises.id'))
    exercise_name: Mapped[str] = mapped_column(String(200), nullable=False)
    preference: Mapped[str] = mapped_column(String(50), nullable=False)  # favorite | disliked

    app_user: Mapped["AppUser"] = relationship("AppUser", back_populates="exercise_preferences")
    exercise: Mapped[Optional["Exercise"]] = relationship("Exercise", back_populates="user_preferences")
    user_exercise: Mapped[Optional["UserExercise"]] = relationship("UserExercise", back_populates="user_preferences")

    __table_args__ = (
        CheckConstraint("preference IN ('favorite', 'disliked')", name='ck_exercise_preference_value'),
        CheckConstraint('(exercise_id IS NOT NULL) <> (user_exercise_id IS NOT NULL)', name='ck_exercise_preference_target'),
        UniqueConstraint('app_user_id', 'exercise_id', name='unique_user_exercise_pref_ex'),
        UniqueConstraint('app_user_id', 'user_exercise_id', name='unique_user_exercise_pref_user_ex'),
    )


class UserExerciseNote(Base):
    """Личная заметка пользователя к упражнению (техника, ощущения, настройки тренажёра)."""
    __tablename__ = 'user_exercise_notes'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False,
                                             index=True)
    exercise_id: Mapped[int] = mapped_column(ForeignKey('exercises.id', ondelete='CASCADE'), nullable=False, index=True)
    note: Mapped[str] = mapped_column(Text, nullable=False, default='', server_default='')
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint('app_user_id', 'exercise_id', name='unique_user_exercise_note'),
    )


class UserExerciseProgressionState(Base):
    """Кэш состояния прогрессии по упражнению.

    СТРОГО ПРОИЗВОДНАЯ таблица: всё содержимое восстановимо из истории.
    Восстанавливают её две функции: progression.state.rebuild_state() —
    всё, кроме records, и progression.records_repository.rebuild_records()
    — колонку records (см. комментарий у неё: разные источники данных, а
    не разные стили). Расхождение чинится пересчётом, а не ручным фиксом;
    при бампе engine_version состояние не мигрируется.
    """

    __tablename__ = "user_exercise_progression_state"
    __table_args__ = (
        UniqueConstraint("app_user_id", "exercise_id", name="uq_progression_state"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    exercise_id: Mapped[int] = mapped_column(
        ForeignKey("exercises.id", ondelete="CASCADE"), nullable=False, index=True
    )

    working_e1rm: Mapped[Optional[float]] = mapped_column(nullable=True)
    training_max: Mapped[Optional[float]] = mapped_column(nullable=True)
    best_e1rm_ever: Mapped[Optional[float]] = mapped_column(nullable=True)
    consecutive_misses: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sessions_since_gain: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_top_weight: Mapped[Optional[float]] = mapped_column(nullable=True)
    last_scheme: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    last_session_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Предварительное предписание на следующий раз: контекст будущей
    # тренировки неизвестен, поэтому считается по tier_fallback и текущей фазе.
    next_prescription: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    # P1-14: личные рекорды по упражнению. Тоже производная, но НЕ от
    # rebuild_state(): та работает по окну HISTORY_LIMIT=12 сессий, а
    # рекорд «за всё время» из окна не выводится — результат двухлетней
    # давности выпал бы и сработал повторно. Пересчёт — rebuild_records()
    # по сырым подходам.
    records: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    recomputed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    engine_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class AdvancedGeneratorPreset(Base):
    __tablename__ = 'advanced_generator_presets'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False,
                                             index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False)
    is_default: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    app_user: Mapped["AppUser"] = relationship("AppUser", back_populates="generator_presets")

    __table_args__ = (UniqueConstraint('app_user_id', 'name', name='unique_preset_name_per_user'),)


class SplitBlueprint(Base):
    __tablename__ = "split_blueprints"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String, nullable=False)
    author_id = Column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True)
    length_days = Column(Integer, nullable=False)
    is_system = Column(Boolean, default=False, nullable=False)

    # Связь со слотами
    slots = relationship("SplitDaySlot", back_populates="blueprint", cascade="all, delete-orphan",
                         order_by="SplitDaySlot.day_order")


# 2. Независимый «Кубик» дня (Day Template)
class DayBlueprint(Base):
    """
    Независимая сущность. Хранится в 'карусели'.
    Если удаляется сплит, этот кубик остается жить и может использоваться в других сплитах.
    """
    __tablename__ = "day_blueprints"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String, nullable=False)  # Например: "Тяжелые ноги" или "Push"
    author_id = Column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True)
    template_type = Column(
        Enum(DayTemplateType, name="day_template_type", values_callable=lambda obj: [e.value for e in obj]),
        nullable=False
    )
    is_system = Column(Boolean, default=False, nullable=False)

    # Целевые мышцы привязаны именно к кубику, а не к слоту
    muscle_targets = relationship("DayMuscleTarget", back_populates="day", cascade="all, delete-orphan")

    @property
    def muscle_target_names(self) -> list[str]:
        """Возвращает плоский список названий мышц для Pydantic"""
        return [m.muscle_group_id for m in self.muscle_targets]


# 3. Связующая таблица: Слот в сплите (Many-to-Many)
class SplitDaySlot(Base):
    """
    Определяет, на каком месте (day_order) стоит конкретный кубик (day_id) в конкретном сплите (blueprint_id).
    Здесь каскадное удаление оправдано: если удаляем сплит, удаляются только его слоты, но сами кубики (DayBlueprint) остаются.
    """
    __tablename__ = "split_day_slots"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    blueprint_id = Column(UUID(as_uuid=True), ForeignKey("split_blueprints.id", ondelete="CASCADE"), nullable=False)

    # Ссылка на независимый кубик
    day_id = Column(UUID(as_uuid=True), ForeignKey("day_blueprints.id"), nullable=False)

    day_order = Column(Integer, nullable=False)

    # Связи
    blueprint = relationship("SplitBlueprint", back_populates="slots")
    day = relationship("DayBlueprint")


# 4. Целевые мышцы
class DayMuscleTarget(Base):
    __tablename__ = "day_muscle_targets"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    day_id = Column(UUID(as_uuid=True), ForeignKey("day_blueprints.id", ondelete="CASCADE"), nullable=False)
    muscle_group_id = Column(String, nullable=False)

    day = relationship("DayBlueprint", back_populates="muscle_targets")


class ActiveMesocycle(Base):
    __tablename__ = "active_mesocycles"

    # ИСПРАВЛЕНО: primary_base -> default
    id = Column(UUID(as_uuid=True), default=uuid.uuid4, primary_key=True)

    # ИСПРАВЛЕНО: тип изменен на BigInteger и добавлен ForeignKey
    user_id = Column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False)

    # ИСПРАВЛЕНО: ссылка на split_blueprints (чертеж всего сплита, а не одного дня)
    blueprint_id = Column(UUID(as_uuid=True), ForeignKey("split_blueprints.id"), nullable=False)

    start_date = Column(Date, nullable=False, default=date.today)
    scheduling_mode = Column(Enum(SchedulingMode), nullable=False)

    # Массив дней: 0 = Понедельник, 6 = Воскресенье (согласно .weekday() в Python)
    allowed_weekdays = Column(ARRAY(Integer), nullable=True)

    # Массив формата [2, 1] -> 2 дня работы, 1 день отдыха
    rolling_pattern = Column(ARRAY(Integer), nullable=True)

    # Дни, когда тренировки полностью заморожены (например, [6] — воскресенье)
    blackout_weekdays = Column(ARRAY(Integer), nullable=True, default=[])

    # Отношения
    scheduled_workouts = relationship("ScheduledWorkout", back_populates="mesocycle", cascade="all, delete-orphan")


class ScheduledWorkout(Base):
    __tablename__ = "scheduled_workouts"

    id = Column(UUID(as_uuid=True), default=uuid.uuid4, primary_key=True)
    mesocycle_id = Column(UUID(as_uuid=True), ForeignKey("active_mesocycles.id", ondelete="CASCADE"), nullable=False)
    blueprint_day_id = Column(UUID(as_uuid=True), nullable=False)  # Конкретный кубик дня из сплита

    scheduled_date = Column(Date, nullable=False)
    status = Column(Enum(WorkoutStatus), nullable=False, default=WorkoutStatus.pending)
    mesocycle_phase = Column(
        Enum(MesocyclePhaseEnum),
        nullable=False,
        default=MesocyclePhaseEnum.medium
    )

    # Строгий порядковый индекс тренировки в мезоцикле для безопасных сдвигов (Shift)
    workout_order = Column(Integer, nullable=False)

    mesocycle = relationship("ActiveMesocycle", back_populates="scheduled_workouts")

    __table_args__ = (
        CheckConstraint("workout_order > 0", name="check_positive_order"),
    )


class WorkoutPlan(Base):
    __tablename__ = "workout_plans"
    circuit_blocks: Mapped[Optional[list[dict]]] = mapped_column(JSONB(none_as_null=True), nullable=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False)
    gym_profile_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    gym_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    # Название генерируется автоматически или задается юзером
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    # НОВОЕ: Теги для каскадной фильтрации
    day_tag: Mapped[str] = mapped_column(String(50), nullable=False, index=True)  # Например: "push", "legs"
    micro_tag: Mapped[str] = mapped_column(String(20), nullable=False,
                                           index=True)  # 'easy', 'medium', 'hard', 'adaptive'
    meso_tag: Mapped[str] = mapped_column(String(20), nullable=False,
                                          index=True)  # 'deload', 'easy', 'medium', 'prefailure', 'failure', 'adaptive'

    # Explicit P1-16 forward reference: history can retain an unarchived source,
    # while future selections must use its replacement. Legacy replacements leave null.
    future_replacement_plan_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("workout_plans.id", ondelete="RESTRICT", name="fk_plan_future_replacement"),
        nullable=True,
    )

    supersedes_plan_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("workout_plans.id", ondelete="SET NULL", name="fk_workout_plans_supersedes_plan_id"),
        nullable=True,
    )
    is_archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    # Связь с упражнениями в плане
    exercises: Mapped[List["WorkoutPlanExercise"]] = relationship(
        "WorkoutPlanExercise",
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="WorkoutPlanExercise.order_index"
    )

    __table_args__ = (
        CheckConstraint(
            "micro_tag IN ('easy', 'medium', 'hard', 'adaptive')",
            name="ck_plan_micro_tag"
        ),
        CheckConstraint(
            "meso_tag IN ('deload', 'easy', 'medium', 'prefailure', 'failure', 'adaptive')",
            name="ck_plan_meso_tag"
        ),
    )


class WorkoutPlanExercise(Base):
    progression_scheme: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    __tablename__ = "workout_plan_exercises"
    tracking_prescription: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plan_id: Mapped[int] = mapped_column(Integer, ForeignKey("workout_plans.id", ondelete="CASCADE"), nullable=False)
    exercise_id: Mapped[int] = mapped_column(Integer, ForeignKey("exercises.id", ondelete="CASCADE"), nullable=False)

    order_index: Mapped[int] = mapped_column(Integer, nullable=False)

    # НОВОЕ: Группировка суперсетов. Если у двух упражнений одинаковый UUID, они в суперсете.
    superset_group_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)

    # Целевое количество подходов
    target_sets: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    load_mode: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    setup_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    load_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    # Переопределения автопилота (если NULL, используем матрицу на лету)
    # Если юзер ввел ренж руками, мы сохраняем его сюда и отключаем подсветку "Оптимально"
    override_reps: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # e.g. "6-8" or "10"
    override_rir: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    plan: Mapped["WorkoutPlan"] = relationship("WorkoutPlan", back_populates="exercises")
    exercise: Mapped["Exercise"] = relationship("Exercise")


class PlanReplacementOperation(Base):
    """Durable result of one plan replacement request."""

    __tablename__ = "plan_replacement_operations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    new_plan_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("workout_plans.id", ondelete="RESTRICT"), nullable=False
    )
    affected_dates: Mapped[list] = mapped_column(JSONB, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "app_user_id", "idempotency_key",
            name="uq_plan_replacement_operation_user_key",
        ),
    )

class AppUserMicrocycle(Base):
    __tablename__ = "app_user_microcycles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False,
                                             index=True)

    # Название сплита (например, "PPLx2 + Rest")
    name: Mapped[str] = mapped_column(String(120), nullable=False)

    # Физическая длина микроцикла в днях (включая дни отдыха)
    length_days: Mapped[int] = mapped_column(Integer, nullable=False)

    # JSONB с маппингом тренировочных дней.
    # Формат: {"1": {"type": "hard", "tag": "push"}, "2": {"type": "rest", "tag": None}, ...}
    days_mapping: Mapped[dict] = mapped_column(JSONB, default=dict, server_default='{}')

    # Флаг текущего активного сплита
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, server_default='false')

    app_user: Mapped["AppUser"] = relationship("AppUser", back_populates="microcycles")

    __table_args__ = (
        CheckConstraint("length_days > 0", name="ck_microcycles_length_positive"),
        UniqueConstraint("app_user_id", "name", name="uq_app_user_microcycle_name"),
    )


class UserCalendarDay(Base):
    __tablename__ = "user_calendar"
    obligation_uuid: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    obligation_origin_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    obligation_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False,
                                             index=True)

    # Главный якорь для фронтенда и Home Screen
    target_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)

    # Связи с твоими сущностями планирования
    user_mesocycle_id: Mapped[Optional[int]] = mapped_column(Integer,
                                                             ForeignKey("app_user_mesocycles.id", ondelete="SET NULL"),
                                                             nullable=True)
    mesocycle_phase_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # Номер текущей фазы

    user_microcycle_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("app_user_microcycles.id",
                                                                                  ondelete="SET NULL"), nullable=True)
    microcycle_day_number: Mapped[Optional[int]] = mapped_column(Integer,
                                                                 nullable=True)  # Какой день внутри сплита (1, 2, 3...)

    # Координаты, по которым мы нашли план (нужно для дебага и аналитики)
    day_tag: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    micro_tag: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    meso_tag: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    # Итоговый тренировочный план на этот день
    plan_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("workout_plans.id", ondelete="SET NULL"),
                                                   nullable=True)

    # P0-08: координата блока. SET NULL — удаление блока не должно уносить дни.
    block_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("training_blocks.id", ondelete="SET NULL"), nullable=True, index=True
    )

    is_rest_day: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    is_blackout: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    # Статус дня: 'planned', 'completed', 'missed', 'skipped'
    status: Mapped[str] = mapped_column(String(20), default="planned", server_default="planned")

    # Фактически залогированная сессия (появится после завершения тренировки)
    actual_workout_session_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)

    # P0-09: принятые пользователем правки предписания на этот день.
    # Список {exercise_id, delta_sets, proposal_id}.
    #
    # Правка живёт НА ДНЕ, а не в WorkoutPlanExercise, потому что
    # UserCalendarDay.plan_id указывает на ПЕРЕИСПОЛЬЗУЕМЫЙ шаблон:
    # SchedulingEngine._score_and_find_best_plan сажает один и тот же план
    # на все подходящие дни, и правка target_sets в плане изменила бы
    # каждый такой день навсегда.
    volume_adjustments: Mapped[Optional[list]] = mapped_column(
        JSONB, nullable=True
    )

    plan = relationship("WorkoutPlan", lazy="noload")


class TrainingBlock(Base):
    """Материализованный тренировочный блок (P0-08).

    phases — СНИМОК фаз мезоцикла, а не ссылка на шаблон: правка шаблона не
    переписывает историю, а досрочная разгрузка вставляется сюда, не трогая
    многоразовый шаблон. Порядок фаз — порядок элементов списка;
    phase_number внутри элемента — СТАБИЛЬНЫЙ идентификатор, который никогда
    не перенумеровывается (на него ссылается WorkoutSession.mesocycle_phase
    уже завершённых сессий).
    """
    __tablename__ = "training_blocks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    block_index: Mapped[int] = mapped_column(Integer, nullable=False)

    user_mesocycle_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("app_user_mesocycles.id", ondelete="SET NULL"), nullable=True
    )
    # SET NULL, а не CASCADE: DELETE /mesocycles/{id} не должен уносить историю блоков.
    mesocycle_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("mesocycles.id", ondelete="SET NULL"), nullable=True
    )
    phases: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")

    user_microcycle_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("app_user_microcycles.id", ondelete="SET NULL"), nullable=True
    )
    microcycle_length: Mapped[int] = mapped_column(Integer, nullable=False)
    split_blueprint_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)

    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    planned_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    actual_end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", server_default="active")
    close_reason: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    entry_state: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    exit_state: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    review_goal_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class VolumeWindow(Base):
    """Снимок ЗАКРЫТОГО окна объёма (P0-09).

    Открытые окна здесь не лежат: они меняются после каждого подхода, и
    кэшировать нечего. Строка создаётся один раз, при закрытии микроцикла.

    landmarks — СНИМОК границ, действовавших на момент закрытия. Таблица
    объявлена калибруемой, и после её правки решение, принятое по старым
    границам, обязано остаться объяснимым: без снимка экран итогов задним
    числом показал бы превышение, которого в тот момент не было.
    """
    __tablename__ = "volume_windows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    block_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("training_blocks.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )

    window_index: Mapped[int] = mapped_column(Integer, nullable=False)
    phase_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    start_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)

    # По мышце: {target, prescribed, performed_direct, performed_indirect}.
    # Каналы факта раздельно, а не эффективной суммой: отношение к
    # превышению прямого объёма жёстче, и без состава этого не выразить.
    muscles: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    adherence: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    landmarks: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class UserExerciseRepOverride(Base):
    """Персональный диапазон повторов на упражнение (P0-08, структурная правка).

    Приоритет источника: plan_override > user_override > microcycle > fallback.
    Выше микроцикла, потому что это осознанный ответ пользователя на плато
    конкретного упражнения; ниже плана, потому что план задаётся под конкретный
    день и остаётся последним словом.

    Уникальность пары (app_user_id, exercise_id) держится индексом
    uq_user_exercise_rep_overrides_user_exercise (app/database.py, _SYNC_INDEXES) —
    init_db не создаёт ограничения на ALTER-колонки, поэтому индекс заведён
    отдельно, тем же способом, что и uq_periodization_proposals_pending.
    """
    __tablename__ = "user_exercise_rep_overrides"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    exercise_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    rep_min: Mapped[int] = mapped_column(Integer, nullable=False)
    rep_max: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PeriodizationProposal(Base):
    """Решение движка, ожидающее подтверждения пользователя (P0-08).

    Отдельная таблица, а не поле блока: структурных предложений на границе
    бывает несколько, они обязаны переживать перезапуск и приезжать на другое
    устройство, а состояние expired («пользователь ничего не сделал, идём по
    плану») где-то надо хранить.
    """
    __tablename__ = "periodization_proposals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    block_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("training_blocks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(48), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    client_uuid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    decided_action: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AppNotification(Base):
    """Durable event shown in the in-app notification centre.

    The row is the source of truth. Push notifications are only a transport and
    will reference this entity when that layer is added.
    """

    __tablename__ = "app_notifications"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    read_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    __table_args__ = (
        UniqueConstraint(
            "app_user_id",
            "dedupe_key",
            name="uq_app_notifications_user_dedupe",
        ),
        Index(
            "ix_app_notifications_user_created",
            "app_user_id",
            "created_at",
            "id",
        ),
    )


class PeriodReport(Base):
    """Неизменный снапшот отчёта за закрытый период.

    Не пересчитывается ни при правке старой тренировки, ни при выкатке новых
    правил: иначе история отчётов перестаёт быть историей — вернувшись к
    июньскому отчёту, человек увидел бы другие цифры. Актуальный пересчёт
    живёт на вкладке Прогресс, это разные инструменты.
    """

    __tablename__ = "period_reports"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    period_type: Mapped[str] = mapped_column(String(8), nullable=False)
    period_start: Mapped[date_type] = mapped_column(Date, nullable=False)
    period_end: Mapped[date_type] = mapped_column(Date, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    # Версия набора правил на момент генерации. Записывается, но задним
    # числом ничего не переписывает — по ней видно, какой логикой собран
    # старый отчёт.
    rules_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    shape_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "app_user_id", "period_type", "period_start",
            name="uq_period_reports_user_type_start",
        ),
    )


class PushDevice(Base):
    """One physical app installation registered for Expo push delivery."""

    __tablename__ = "push_devices"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    installation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    expo_push_token: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    timezone_offset_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    push_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    disabled_event_types: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    # P1-06: id каналов Android, сообщённые самим устройством. Параметры
    # канала неизменяемы после создания, поэтому смена важности требует
    # НОВОГО id — и сервер не имеет права его хардкодить, иначе обновившись
    # раньше клиента отправит пуш в несуществующий канал. NULL = сборка до
    # P1-06, ей шлём LEGACY_CHANNEL_ID.
    notification_channel_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    quiet_channel_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    disabled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("app_user_id", "installation_id", name="uq_push_devices_user_installation"),
    )


class PushDelivery(Base):
    """Durable delivery state for one notification on one device."""

    __tablename__ = "push_deliveries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    notification_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_notifications.id", ondelete="CASCADE"), nullable=False, index=True
    )
    device_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("push_devices.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    expo_ticket_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    receipt_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("notification_id", "device_id", name="uq_push_delivery_notification_device"),
    )
class WorkoutRoutine(Base):
    """User-managed one-workout structure, separate from WorkoutPlan."""

    __tablename__ = "workout_routines"
    circuit_blocks: Mapped[Optional[list[dict]]] = mapped_column(JSONB(none_as_null=True), nullable=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    client_uuid: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    app_user: Mapped["AppUser"] = relationship("AppUser", back_populates="routines")
    exercises: Mapped[List["WorkoutRoutineExercise"]] = relationship(
        "WorkoutRoutineExercise",
        back_populates="routine",
        cascade="all, delete-orphan",
        order_by="WorkoutRoutineExercise.order_index",
    )

    __table_args__ = (
        UniqueConstraint(
            "app_user_id", "client_uuid", name="uq_workout_routines_user_client_uuid"
        ),
        CheckConstraint("sort_order >= 0", name="ck_workout_routines_sort_order"),
    )


class WorkoutRoutineExercise(Base):
    tracking_prescription: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    __tablename__ = "workout_routine_exercises"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    routine_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("workout_routines.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    exercise_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("exercises.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    order_index: Mapped[int] = mapped_column(Integer, nullable=False)
    superset_group: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    target_sets: Mapped[int] = mapped_column(Integer, nullable=False)
    set_kinds: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    rep_min: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    rep_max: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    target_rir: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    rest_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    routine: Mapped["WorkoutRoutine"] = relationship(
        "WorkoutRoutine", back_populates="exercises"
    )
    exercise: Mapped["Exercise"] = relationship("Exercise")

    __table_args__ = (
        UniqueConstraint(
            "routine_id", "order_index", name="uq_workout_routine_exercise_order"
        ),
        CheckConstraint(
            "order_index >= 0", name="ck_workout_routine_exercise_order"
        ),
        CheckConstraint(
            "target_sets > 0", name="ck_workout_routine_exercise_target_sets"
        ),
        CheckConstraint(
            "rep_min IS NULL OR rep_min > 0",
            name="ck_workout_routine_exercise_rep_min",
        ),
        CheckConstraint(
            "rep_max IS NULL OR rep_max >= rep_min",
            name="ck_workout_routine_exercise_rep_max",
        ),
        CheckConstraint(
            "target_rir IS NULL OR target_rir BETWEEN 0 AND 10",
            name="ck_workout_routine_exercise_target_rir",
        ),
        CheckConstraint(
            "rest_seconds IS NULL OR rest_seconds >= 0",
            name="ck_workout_routine_exercise_rest_seconds",
        ),
    )


class WorkoutImportMlRequestRecord(Base):
    """Metadata-only request audit; image and model bodies are never stored."""

    __tablename__ = "workout_import_ml_requests"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    app_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    request_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    image_count: Mapped[int] = mapped_column(Integer, nullable=False)
    byte_count: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    __table_args__ = (
        UniqueConstraint(
            "app_user_id", "idempotency_key", name="uq_workout_import_ml_user_idempotency"
        ),
        CheckConstraint("image_count BETWEEN 1 AND 3", name="ck_workout_import_ml_image_count"),
        CheckConstraint("byte_count BETWEEN 1 AND 8388608", name="ck_workout_import_ml_byte_count"),
        CheckConstraint("latency_ms IS NULL OR latency_ms >= 0", name="ck_workout_import_ml_latency"),
        CheckConstraint(
            "status IN ('reserved', 'completed', 'rate_limited', 'timeout', 'unavailable', 'invalid_response', 'invalid_image', 'payload_too_large')",
            name="ck_workout_import_ml_status",
        ),
        Index("ix_workout_import_ml_user_created", "app_user_id", "created_at"),
    )


class ExerciseLoadReference(Base):
    """First accepted positive normalization reference for a physical context."""
    __tablename__ = "exercise_load_references"
    id = Column(BigInteger, primary_key=True)
    owner = Column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False)
    exercise_source = Column(String(32), nullable=False)
    exercise_id = Column(Integer, nullable=False)
    physical_key = Column(Text, nullable=False)
    model_version = Column(String(64), nullable=False)
    value_kg = Column(Numeric(12, 4), nullable=False)
    source = Column(String(64), nullable=False)
    source_set_uuid = Column(UUID(as_uuid=True), nullable=True)
    observed_at = Column(DateTime(timezone=True), nullable=False)
    __table_args__ = (
        UniqueConstraint("owner", "exercise_source", "exercise_id", "physical_key", "model_version", name="uq_exercise_load_reference_context"),
        CheckConstraint("value_kg > 0", name="ck_exercise_load_reference_positive"),
    )


class BandSet(Base):
    __tablename__ = 'band_sets'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    ownership: Mapped[str] = mapped_column(String(16), nullable=False)
    gym_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey('gym_profiles.id', ondelete='CASCADE'), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    order_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        CheckConstraint("(ownership = 'personal' AND gym_id IS NULL) OR (ownership = 'gym' AND gym_id IS NOT NULL)", name='ck_band_set_ownership'),
        CheckConstraint('revision > 0 AND order_revision > 0', name='ck_band_set_revision'),
    )


class Band(Base):
    __tablename__ = 'bands'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('band_sets.id', ondelete='CASCADE'), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    nominal_min_kg: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    nominal_max_kg: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        CheckConstraint('position >= 0', name='ck_band_position'),
        CheckConstraint('(nominal_min_kg IS NULL OR nominal_min_kg >= 0) AND (nominal_max_kg IS NULL OR nominal_max_kg >= 0) AND (nominal_min_kg IS NULL OR nominal_max_kg IS NULL OR nominal_min_kg <= nominal_max_kg)', name='ck_band_nominal'),
    )


class BandSetOrderVersion(Base):
    __tablename__ = 'band_set_order_versions'
    set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('band_sets.id', ondelete='CASCADE'), primary_key=True)
    order_revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    band_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
    __table_args__ = (CheckConstraint('order_revision > 0', name='ck_band_order_revision'),)


class BandAvailabilityDefault(Base):
    __tablename__ = 'band_availability_defaults'
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('app_users.id', ondelete='CASCADE'), primary_key=True)
    gym_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('gym_profiles.id', ondelete='CASCADE'), primary_key=True)
    set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('band_sets.id', ondelete='CASCADE'), primary_key=True)
    default_bring: Mapped[bool] = mapped_column(Boolean, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    __table_args__ = (CheckConstraint('revision > 0', name='ck_band_availability_revision'),)
