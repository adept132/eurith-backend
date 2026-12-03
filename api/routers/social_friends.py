from uuid import UUID

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert

from api.routers.social import Db, User, router
from api.services.social.friendships import find_friendship, other_profile, relation_for
from api.services.social.models import SocialFriendship
from api.services.social.profiles import profile_card, require_profile


class ProfileInput(BaseModel):
    profile_id: UUID


@router.get("/friends")
async def list_friends(db: Db, user: User):
    viewer = await require_profile(db, user.id)
    rows = (await db.scalars(select(SocialFriendship).where(or_(
        SocialFriendship.first_id == viewer.id, SocialFriendship.second_id == viewer.id,
    )))).all()
    result: dict[str, list] = {"friends": [], "incoming": [], "outgoing": []}
    for row in rows:
        try:
            card = await profile_card(db, user.id, other_profile(row, viewer.id))
        except HTTPException as error:
            if error.status_code != 404:
                raise
            continue
        relation = relation_for(row, viewer.id)
        if relation == "friends":
            result["friends"].append(card)
        else:
            bucket = "incoming" if relation == "incoming_pending" else "outgoing"
            result[bucket].append({"request_id": row.id, "profile": card})
    return result


@router.post("/friend-requests")
async def send_request(payload: ProfileInput, db: Db, user: User):
    viewer = await require_profile(db, user.id)
    if payload.profile_id == viewer.id:
        raise HTTPException(422, detail={"error": "social_self_request"})
    await profile_card(db, user.id, payload.profile_id)
    first, second = sorted((viewer.id, payload.profile_id))
    await db.execute(insert(SocialFriendship).values(
        first_id=first, second_id=second, requested_by=viewer.id, accepted=False,
    ).on_conflict_do_nothing(index_elements=["first_id", "second_id"]))
    row = await find_friendship(db, first, second)
    if row is None:
        raise HTTPException(409, detail={"error": "social_request_unavailable"})
    result = {"request_id": row.id, "profile": await profile_card(db, user.id, payload.profile_id)}
    await db.commit()
    return result


async def _owned_request(db: Db, user: User, request_id: UUID):
    viewer = await require_profile(db, user.id)
    row = await db.scalar(select(SocialFriendship).where(
        SocialFriendship.id == request_id, or_(
            SocialFriendship.first_id == viewer.id, SocialFriendship.second_id == viewer.id,
        ),
    ).with_for_update())
    if row is None:
        raise HTTPException(404, detail={"error": "social_request_unavailable"})
    return viewer, row


@router.post("/friend-requests/{request_id}/accept")
async def accept_request(request_id: UUID, db: Db, user: User):
    viewer, row = await _owned_request(db, user, request_id)
    if row.requested_by == viewer.id:
        raise HTTPException(404, detail={"error": "social_request_unavailable"})
    row.accepted = True
    await db.flush()
    card = await profile_card(db, user.id, other_profile(row, viewer.id))
    await db.commit()
    return card


@router.post("/friend-requests/{request_id}/decline", status_code=204)
@router.delete("/friend-requests/{request_id}", status_code=204)
async def clear_request(request_id: UUID, db: Db, user: User, request: Request):
    viewer, row = await _owned_request(db, user, request_id)
    initiated = row.requested_by == viewer.id
    if row.accepted or initiated != (request.method == "DELETE"):
        raise HTTPException(404, detail={"error": "social_request_unavailable"})
    await db.delete(row)
    await db.commit()
    return Response(status_code=204)


@router.delete("/friends/{profile_id}", status_code=204)
async def remove_friend(profile_id: UUID, db: Db, user: User):
    viewer = await require_profile(db, user.id)
    row = await find_friendship(db, viewer.id, profile_id)
    if row is not None and row.accepted:
        await db.delete(row)
        await db.commit()
    return Response(status_code=204)
