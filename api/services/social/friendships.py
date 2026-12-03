from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.schemas.social import Relation
from api.services.social.models import SocialFriendship


async def find_friendship(db: AsyncSession, first: UUID, second: UUID) -> SocialFriendship | None:
    low, high = sorted((first, second))
    return await db.scalar(select(SocialFriendship).where(
        SocialFriendship.first_id == low, SocialFriendship.second_id == high,
    ))


def relation_for(row: SocialFriendship | None, viewer: UUID) -> Relation:
    if row is None:
        return "none"
    if row.accepted:
        return "friends"
    return "outgoing_pending" if row.requested_by == viewer else "incoming_pending"


def other_profile(row: SocialFriendship, viewer: UUID) -> UUID:
    return row.second_id if row.first_id == viewer else row.first_id
