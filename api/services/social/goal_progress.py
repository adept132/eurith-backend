from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.models import WorkoutSession
from api.services.social.models import SocialGoal, SocialGoalParticipant, SocialMembership, SocialProfile
from api.services.social.profiles import profile_card


def eligible_workouts(goal: SocialGoal, now: datetime):
    return (
        WorkoutSession.status == "finished",
        WorkoutSession.import_source.is_(None),
        WorkoutSession.finished_at >= WorkoutSession.started_at,
        WorkoutSession.finished_at >= goal.starts_at,
        WorkoutSession.finished_at < goal.ends_at,
        WorkoutSession.finished_at <= now,
    )


async def retain_finished_result(db: AsyncSession, membership: SocialMembership) -> None:
    now = datetime.now(timezone.utc)
    owner_id = await db.scalar(select(SocialProfile.app_user_id).where(SocialProfile.id == membership.profile_id))
    rows = (await db.execute(select(SocialGoalParticipant, SocialGoal)
        .join(SocialGoal, SocialGoal.id == SocialGoalParticipant.goal_id)
        .where(SocialGoalParticipant.membership_id == membership.id, SocialGoal.ends_at <= now))).all()
    for participant, goal in rows:
        completed = await db.scalar(select(func.count(WorkoutSession.id)).where(
            WorkoutSession.app_user_id == owner_id, *eligible_workouts(goal, now),
        ))
        participant.met_at_late_departure = (completed or 0) >= participant.target
    await db.flush()


async def read_goal_progress(db: AsyncSession, goal: SocialGoal, user_id: int) -> dict:
    now = datetime.now(timezone.utc)
    roster = (await db.execute(select(
        SocialGoalParticipant, SocialMembership.profile_id, SocialProfile.app_user_id,
    ).outerjoin(SocialMembership, SocialMembership.id == SocialGoalParticipant.membership_id)
     .outerjoin(SocialProfile, SocialProfile.id == SocialMembership.profile_id)
     .where(SocialGoalParticipant.goal_id == goal.id)
     .order_by(SocialGoalParticipant.id))).all()
    ids = [owner_id for _, _, owner_id in roster if owner_id is not None]
    counts = dict((await db.execute(
        select(WorkoutSession.app_user_id, func.count(WorkoutSession.id)).where(
            WorkoutSession.app_user_id.in_(ids),
            *eligible_workouts(goal, now),
        ).group_by(WorkoutSession.app_user_id)
    )).all())
    participants = []
    met = bool(roster)
    for participant, profile_id, owner_id in roster:
        if profile_id is None:
            participants.append({"state": "left"})
            met = met and participant.met_at_late_departure is True
            continue
        try:
            card = await profile_card(db, user_id, profile_id)
        except HTTPException as error:
            if error.status_code != 404:
                raise
            participants.append({"state": "left"})
            met = False
            continue
        completed = counts.get(owner_id, 0)
        reached = completed >= participant.target
        participants.append({"profile": card, "target": participant.target, "completed": completed,
                             "met": reached, "is_self": owner_id == user_id})
        met = met and reached
    participants.sort(key=lambda member: not member.get("is_self", False))
    ended = now >= goal.ends_at
    return {
        "goal_id": goal.id, "group_id": goal.group_id, "starts_at": goal.starts_at,
        "ends_at": goal.ends_at, "timezone": goal.timezone, "participants": participants,
        "phase": "ended" if ended else "active",
        "outcome": ("met" if met else "not_met") if ended else "pending",
    }
