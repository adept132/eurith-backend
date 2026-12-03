from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.social.friendships import find_friendship
from api.services.social.models import SocialGroup, SocialMembership


def group_not_found() -> HTTPException:
    return HTTPException(404, detail={"error": "social_group_unavailable"})


async def load_group(db: AsyncSession, group_id: UUID, *, lock: bool = False) -> SocialGroup:
    query = select(SocialGroup).where(SocialGroup.id == group_id, SocialGroup.closed.is_(False))
    group = await db.scalar(query.with_for_update() if lock else query)
    if group is None:
        raise group_not_found()
    return group


async def group_member(db: AsyncSession, group_id: UUID, profile_id: UUID):
    return await db.scalar(select(SocialMembership).where(
        SocialMembership.group_id == group_id, SocialMembership.profile_id == profile_id,
    ))


async def require_member(db: AsyncSession, group_id: UUID, profile_id: UUID) -> SocialMembership:
    membership = await group_member(db, group_id, profile_id)
    if membership is None or not membership.accepted:
        raise group_not_found()
    return membership


async def group_members(db: AsyncSession, group_id: UUID) -> list[SocialMembership]:
    rows = await db.scalars(select(SocialMembership).where(SocialMembership.group_id == group_id))
    return list(rows)


async def invite_member(db: AsyncSession, group: SocialGroup, profile_id: UUID) -> None:
    if group.owner_id is None or profile_id == group.owner_id:
        raise HTTPException(422, detail={"error": "social_friend_required"})
    friendship = await find_friendship(db, group.owner_id, profile_id)
    if friendship is None or not friendship.accepted:
        raise HTTPException(422, detail={"error": "social_friend_required"})
    if await group_member(db, group.id, profile_id) is not None:
        return
    if len(await group_members(db, group.id)) >= 5:
        raise HTTPException(409, detail={"error": "social_group_full"})
    db.add(SocialMembership(group_id=group.id, profile_id=profile_id, accepted=False))
    await db.flush()


async def close_owned_groups(db: AsyncSession, profile_id: UUID) -> None:
    await db.execute(update(SocialGroup).where(SocialGroup.owner_id == profile_id).values(closed=True))
