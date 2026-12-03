from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, Response
from pydantic import BaseModel, Field, StrictInt, StringConstraints
from sqlalchemy import select

from api.routers.social import Db, User, router
from api.routers.social_friends import ProfileInput
from api.services.social.goal_progress import read_goal_progress, retain_finished_result
from api.services.social.goals import goal_window, require_goal_participant
from api.services.social.groups import (
    group_member, group_members, group_not_found, invite_member, load_group, require_member,
)
from api.services.social.models import SocialGoal, SocialGoalParticipant, SocialGroup, SocialMembership
from api.services.social.profiles import profile_card, require_profile

Target = Annotated[StrictInt, Field(ge=1, le=7)]


class GroupInput(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    friend_profile_ids: list[UUID] = Field(default_factory=list, max_length=4)


class GoalDraft(BaseModel):
    timezone: str = Field(max_length=128)
    default_target: Target
    overrides: dict[UUID, Target] = Field(default_factory=dict, max_length=5)


class GoalStart(BaseModel):
    draft_revision: UUID


async def owned_group(db: Db, user: User, group_id: UUID):
    viewer = await require_profile(db, user.id)
    group = await load_group(db, group_id, lock=True)
    if group.owner_id != viewer.id:
        raise group_not_found()
    return group


@router.post("/groups", status_code=201)
async def create_group(payload: GroupInput, db: Db, user: User):
    owner = await require_profile(db, user.id)
    group = SocialGroup(owner_id=owner.id, name=payload.name)
    db.add(group)
    await db.flush()
    db.add(SocialMembership(group_id=group.id, profile_id=owner.id, accepted=True))
    await db.flush()
    for profile_id in dict.fromkeys(payload.friend_profile_ids):
        await invite_member(db, group, profile_id)
    group_id = group.id
    await db.commit()
    return {"group_id": group_id}


@router.get("/groups")
async def list_groups(db: Db, user: User):
    viewer = await require_profile(db, user.id)
    active_goal = (select(SocialGoal.id)
        .join(SocialGoalParticipant, SocialGoalParticipant.goal_id == SocialGoal.id)
        .where(SocialGoal.group_id == SocialGroup.id,
               SocialGoalParticipant.membership_id == SocialMembership.id,
               SocialGoal.ends_at > datetime.now(timezone.utc))
        .correlate(SocialGroup, SocialMembership).limit(1).scalar_subquery())
    rows = (await db.execute(select(SocialGroup, SocialMembership, active_goal).join(
        SocialMembership, SocialMembership.group_id == SocialGroup.id,
    ).where(SocialMembership.profile_id == viewer.id, SocialGroup.closed.is_(False)))).all()
    return [{"group_id": group.id, "name": group.name, "accepted": member.accepted,
             "is_owner": group.owner_id == viewer.id, "active_goal_id": goal_id} for group, member, goal_id in rows]


@router.get("/groups/{group_id}")
async def get_group(group_id: UUID, db: Db, user: User):
    viewer = await require_profile(db, user.id)
    group = await load_group(db, group_id)
    own = await require_member(db, group_id, viewer.id)
    latest = await db.scalar(select(SocialGoal).where(
        SocialGoal.group_id == group_id
    ).order_by(SocialGoal.starts_at.desc()).limit(1))
    participant = None
    if latest:
        participant = await db.scalar(select(SocialGoalParticipant.id).where(
            SocialGoalParticipant.goal_id == latest.id,
            SocialGoalParticipant.membership_id == own.id,
        ))
    members = []
    accepted_ids = set()
    for member in await group_members(db, group_id):
        try:
            card = await profile_card(db, user.id, member.profile_id)
        except HTTPException as error:
            if error.status_code != 404:
                raise
            continue
        members.append({"profile": card, "accepted": member.accepted, "is_owner": group.owner_id == member.profile_id})
        if member.accepted:
            accepted_ids.add(str(member.profile_id))
    draft = group.draft
    if draft:
        visible_ids = accepted_ids if group.owner_id == viewer.id else {str(viewer.id)}
        if latest and latest.ends_at > datetime.now(timezone.utc) and participant is None:
            draft = None
        else:
            draft = {**draft, "overrides": {
                key: value for key, value in draft["overrides"].items() if key in visible_ids
            }}
    return {
        "group_id": group.id, "name": group.name, "is_owner": group.owner_id == viewer.id,
        "members": members, "draft": draft, "draft_revision": group.draft_revision if group.owner_id == viewer.id else None,
        "visible_goal_id": latest.id if latest and participant else None,
        "has_active_goal": bool(latest and latest.ends_at > datetime.now(timezone.utc)),
    }


@router.post("/groups/{group_id}/invitations", status_code=204)
async def invite_to_group(group_id: UUID, payload: ProfileInput, db: Db, user: User):
    group = await owned_group(db, user, group_id)
    await invite_member(db, group, payload.profile_id)
    await db.commit()
    return Response(status_code=204)


@router.post("/groups/{group_id}/membership/accept", status_code=204)
async def accept_membership(group_id: UUID, db: Db, user: User):
    viewer = await require_profile(db, user.id)
    await load_group(db, group_id, lock=True)
    member = await group_member(db, group_id, viewer.id)
    if member is None:
        raise group_not_found()
    member.accepted = True
    await db.commit()
    return Response(status_code=204)


@router.delete("/groups/{group_id}/membership/me", status_code=204)
async def leave_group(group_id: UUID, db: Db, user: User):
    viewer = await require_profile(db, user.id)
    group = await load_group(db, group_id, lock=True)
    member = await group_member(db, group_id, viewer.id)
    if member is None:
        raise group_not_found()
    if group.owner_id == viewer.id:
        group.closed = True
    await retain_finished_result(db, member)
    await db.delete(member)
    await db.commit()
    return Response(status_code=204)


@router.delete("/groups/{group_id}/members/{profile_id}", status_code=204)
async def remove_member(group_id: UUID, profile_id: UUID, db: Db, user: User):
    group = await owned_group(db, user, group_id)
    if group.owner_id == profile_id:
        raise HTTPException(422, detail={"error": "social_owner_requires_leave"})
    member = await group_member(db, group_id, profile_id)
    if member is not None:
        await retain_finished_result(db, member)
        await db.delete(member)
        await db.commit()
    return Response(status_code=204)


@router.put("/groups/{group_id}/goal-draft")
async def save_goal_draft(group_id: UUID, payload: GoalDraft, db: Db, user: User):
    group = await owned_group(db, user, group_id)
    try:
        ZoneInfo(payload.timezone)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise HTTPException(422, detail={"error": "social_timezone_invalid"}) from error
    member_ids = {row.profile_id for row in await group_members(db, group_id) if row.accepted}
    if payload.overrides.keys() - member_ids:
        raise HTTPException(422, detail={"error": "social_target_member_invalid"})
    draft = payload.model_dump(mode="json")
    if group.draft != draft or group.draft_revision is None:
        group.draft = draft
        group.draft_revision = uuid4()
    revision = group.draft_revision
    await db.commit()
    return {"draft_revision": revision}


@router.post("/groups/{group_id}/goals", status_code=201)
async def start_goal(group_id: UUID, payload: GoalStart, db: Db, user: User):
    group = await owned_group(db, user, group_id)
    existing = await db.scalar(select(SocialGoal).where(
        SocialGoal.group_id == group_id, SocialGoal.draft_revision == payload.draft_revision,
    ))
    if existing is not None:
        return await read_goal_progress(db, existing, user.id)
    if group.draft is None or group.draft_revision != payload.draft_revision:
        raise HTTPException(409, detail={"error": "social_goal_draft_changed"})
    now = datetime.now(timezone.utc)
    active = await db.scalar(select(SocialGoal.id).where(SocialGoal.group_id == group_id, SocialGoal.ends_at > now))
    if active is not None:
        raise HTTPException(409, detail={"error": "social_goal_already_active"})
    members = [row for row in await group_members(db, group_id) if row.accepted]
    if not 2 <= len(members) <= 5:
        raise HTTPException(422, detail={"error": "social_goal_group_size"})
    draft = GoalDraft.model_validate(group.draft)
    start, end = goal_window(now, draft.timezone)
    goal = SocialGoal(group_id=group_id, draft_revision=payload.draft_revision, starts_at=start,
                      ends_at=end, timezone=draft.timezone, default_target=draft.default_target)
    db.add(goal)
    await db.flush()
    db.add_all([SocialGoalParticipant(
        goal_id=goal.id, membership_id=member.id,
        target=draft.overrides.get(member.profile_id, draft.default_target),
    ) for member in members])
    group.draft_revision = uuid4()
    await db.flush()
    result = await read_goal_progress(db, goal, user.id)
    await db.commit()
    return result


@router.get("/goals/{goal_id}")
async def get_goal(goal_id: UUID, db: Db, user: User):
    viewer = await require_profile(db, user.id)
    goal = await require_goal_participant(db, goal_id, viewer.id)
    return await read_goal_progress(db, goal, user.id)
