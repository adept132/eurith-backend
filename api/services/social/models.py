from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, JSON, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from api.services.models import Base


class SocialProfile(Base):
    __tablename__ = "social_profiles"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    app_user_id: Mapped[int] = mapped_column(
        ForeignKey("app_users.id", ondelete="CASCADE"), unique=True
    )
    nickname: Mapped[str] = mapped_column(Text)
    avatar: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)


class SocialInvite(Base):
    __tablename__ = "social_invites"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    profile_id: Mapped[UUID] = mapped_column(ForeignKey("social_profiles.id", ondelete="CASCADE"), index=True)
    token_digest: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SocialFriendship(Base):
    __tablename__ = "social_friendships"
    __table_args__ = (
        UniqueConstraint("first_id", "second_id"),
        CheckConstraint("first_id <> second_id AND (requested_by = first_id OR requested_by = second_id)"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    first_id: Mapped[UUID] = mapped_column(ForeignKey("social_profiles.id", ondelete="CASCADE"), index=True)
    second_id: Mapped[UUID] = mapped_column(ForeignKey("social_profiles.id", ondelete="CASCADE"), index=True)
    requested_by: Mapped[UUID] = mapped_column(ForeignKey("social_profiles.id", ondelete="CASCADE"))
    accepted: Mapped[bool] = mapped_column(Boolean, default=False)


class SocialGroup(Base):
    __tablename__ = "social_groups"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_id: Mapped[UUID | None] = mapped_column(ForeignKey("social_profiles.id", ondelete="SET NULL"), index=True)
    name: Mapped[str] = mapped_column(Text)
    closed: Mapped[bool] = mapped_column(Boolean, default=False)
    draft: Mapped[dict | None] = mapped_column(JSON)
    draft_revision: Mapped[UUID | None] = mapped_column()


class SocialMembership(Base):
    __tablename__ = "social_memberships"
    __table_args__ = (UniqueConstraint("group_id", "profile_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    group_id: Mapped[UUID] = mapped_column(ForeignKey("social_groups.id", ondelete="CASCADE"))
    profile_id: Mapped[UUID] = mapped_column(ForeignKey("social_profiles.id", ondelete="CASCADE"), index=True)
    accepted: Mapped[bool] = mapped_column(Boolean, default=False)


class SocialGoal(Base):
    __tablename__ = "social_goals"
    __table_args__ = (UniqueConstraint("group_id", "draft_revision"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    group_id: Mapped[UUID] = mapped_column(ForeignKey("social_groups.id", ondelete="CASCADE"))
    draft_revision: Mapped[UUID] = mapped_column()
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(String(128))
    default_target: Mapped[int] = mapped_column()


class SocialGoalParticipant(Base):
    __tablename__ = "social_goal_participants"
    __table_args__ = (UniqueConstraint("goal_id", "membership_id"), CheckConstraint("target BETWEEN 1 AND 7"))

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    goal_id: Mapped[UUID] = mapped_column(ForeignKey("social_goals.id", ondelete="CASCADE"))
    membership_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("social_memberships.id", ondelete="SET NULL"), index=True
    )
    target: Mapped[int] = mapped_column()
    met_at_late_departure: Mapped[bool | None] = mapped_column(Boolean)
