from io import BytesIO
from unicodedata import category, normalize
from uuid import UUID

from fastapi import HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.schemas.social import SocialProfileCard
from api.services.body_photo_images import normalize_photo
from api.services.models import AppUser
from api.services.social.friendships import find_friendship, relation_for
from api.services.social.models import SocialMembership, SocialProfile

MAX_AVATAR_BYTES = 5 * 1024 * 1024


def validated_nickname(value: str) -> str:
    value = normalize("NFC", value.strip())
    classes = [category(char) for char in value]
    length = sum(not group.startswith("M") for group in classes)
    if (
        not 2 <= length <= 32
        or len(value) > 256
        or any(group.startswith("C") for group in classes)
        or classes[0].startswith("M")
    ):
        raise HTTPException(422, detail={"error": "invalid_social_nickname"})
    return value


def _normalize_avatar(data: bytes, content_type: str) -> bytes:
    normalized = normalize_photo(data, content_type)
    with Image.open(BytesIO(normalized.full)) as image:
        image.thumbnail((256, 256), Image.Resampling.LANCZOS)
        result = BytesIO()
        image.save(result, format="JPEG", quality=85, exif=b"")
        return result.getvalue()


async def read_avatar(upload: UploadFile) -> bytes:
    try:
        data = await upload.read(MAX_AVATAR_BYTES + 1)
        if len(data) > MAX_AVATAR_BYTES:
            raise HTTPException(413, detail={"error": "social_avatar_too_large"})
        return await run_in_threadpool(_normalize_avatar, data, upload.content_type or "")
    except ValueError as exc:
        raise HTTPException(422, detail={"error": "invalid_social_avatar"}) from exc
    finally:
        await upload.close()


async def own_profile(db: AsyncSession, user_id: int) -> SocialProfile | None:
    return await db.scalar(select(SocialProfile).where(SocialProfile.app_user_id == user_id))


async def require_profile(db: AsyncSession, user_id: int) -> SocialProfile:
    profile = await own_profile(db, user_id)
    if profile is None:
        raise HTTPException(409, detail={"error": "social_profile_required"})
    return profile


async def profile_card(db: AsyncSession, user_id: int, profile_id: UUID) -> SocialProfileCard:
    row = (
        await db.execute(
            select(SocialProfile.id, SocialProfile.app_user_id, SocialProfile.nickname,
                   SocialProfile.avatar.is_not(None))
            .join(AppUser, AppUser.id == SocialProfile.app_user_id)
            .where(SocialProfile.id == profile_id, AppUser.deletion_requested_at.is_(None))
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, detail={"error": "social_profile_not_found"})
    viewer = await own_profile(db, user_id) if user_id != row[1] else None
    relation = "self" if user_id == row[1] else "none"
    if viewer is not None:
        relation = relation_for(await find_friendship(db, viewer.id, profile_id), viewer.id)
    return SocialProfileCard(
        profile_id=row[0], nickname=row[2], has_avatar=row[3],
        relation=relation,
    )


async def lock_account(db: AsyncSession, user_id: int) -> None:
    await db.scalar(select(AppUser.id).where(AppUser.id == user_id).with_for_update())


async def delete_social_profile(db: AsyncSession, user_id: int) -> None:
    await lock_account(db, user_id)
    profile = await own_profile(db, user_id)
    if profile is not None:
        from api.services.social.goal_progress import retain_finished_result
        from api.services.social.groups import close_owned_groups

        await close_owned_groups(db, profile.id)
        memberships = await db.scalars(select(SocialMembership).where(SocialMembership.profile_id == profile.id))
        for membership in memberships:
            await retain_finished_result(db, membership)
        await db.delete(profile)
        await db.flush()
