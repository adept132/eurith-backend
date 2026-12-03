from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db
from api.schemas.social import NicknameUpdate, OwnSocialProfile, SocialProfileCard
from api.services.app_user_service import get_current_app_user
from api.services.models import AppUser
from api.services.social.models import SocialProfile
from api.services.social.profiles import (
    delete_social_profile,
    lock_account,
    own_profile,
    profile_card,
    read_avatar,
    require_profile,
    validated_nickname,
)

router = APIRouter(prefix="/social", tags=["social"])
Db = Annotated[AsyncSession, Depends(get_db)]
User = Annotated[AppUser, Depends(get_current_app_user)]


@router.get("/me", response_model=OwnSocialProfile)
async def get_own_social_profile(db: Db, user: User):
    profile = await own_profile(db, user.id)
    return OwnSocialProfile(profile=await profile_card(db, user.id, profile.id) if profile else None)


@router.post("/me", status_code=201, response_model=SocialProfileCard)
async def create_social_profile(
    db: Db, user: User, nickname: Annotated[str, Form()],
    avatar: Annotated[UploadFile | None, File()] = None,
):
    name = validated_nickname(nickname)
    image = await read_avatar(avatar) if avatar is not None else None
    await lock_account(db, user.id)
    profile = await own_profile(db, user.id)
    if profile is None:
        profile = SocialProfile(app_user_id=user.id, nickname=name, avatar=image)
        db.add(profile)
        await db.flush()
    result = await profile_card(db, user.id, profile.id)
    await db.commit()
    return result


@router.patch("/me", response_model=SocialProfileCard)
async def update_social_profile(payload: NicknameUpdate, db: Db, user: User):
    profile = await require_profile(db, user.id)
    profile.nickname = validated_nickname(payload.nickname)
    await db.flush()
    result = await profile_card(db, user.id, profile.id)
    await db.commit()
    return result


@router.delete("/me", status_code=204)
async def remove_social_profile(db: Db, user: User):
    await delete_social_profile(db, user.id)
    await db.commit()
    return Response(status_code=204)


@router.put("/me/avatar", response_model=SocialProfileCard)
async def replace_avatar(db: Db, user: User, avatar: Annotated[UploadFile, File()]):
    profile = await require_profile(db, user.id)
    profile.avatar = await read_avatar(avatar)
    await db.flush()
    result = await profile_card(db, user.id, profile.id)
    await db.commit()
    return result


@router.delete("/me/avatar", status_code=204)
async def remove_avatar(db: Db, user: User):
    profile = await require_profile(db, user.id)
    profile.avatar = None
    await db.commit()
    return Response(status_code=204)


@router.get("/profiles/{profile_id}", response_model=SocialProfileCard)
async def get_social_profile(profile_id: UUID, db: Db, user: User):
    return await profile_card(db, user.id, profile_id)


@router.get("/profiles/{profile_id}/avatar")
async def get_social_avatar(profile_id: UUID, db: Db, user: User):
    await profile_card(db, user.id, profile_id)
    image = await db.scalar(select(SocialProfile.avatar).where(SocialProfile.id == profile_id))
    if image is None:
        raise HTTPException(404, detail={"error": "social_avatar_not_found"})
    return Response(image, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
