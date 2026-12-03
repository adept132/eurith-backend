from datetime import datetime, timezone
from html import escape
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select

from api.routers.social import Db, User, router as social_router
from api.schemas.social import SocialProfileCard
from api.services.social.invites import digest_token, issue_invite
from api.services.social.models import SocialInvite
from api.services.social.profiles import profile_card, require_profile

router = APIRouter(tags=["social links"])


@social_router.post("/invites", status_code=201)
async def create_invite(db: Db, user: User):
    profile = await require_profile(db, user.id)
    result = await issue_invite(db, profile.id)
    await db.commit()
    return result


@social_router.get("/invites")
async def active_invites(db: Db, user: User):
    profile = await require_profile(db, user.id)
    rows = (await db.scalars(select(SocialInvite).where(
        SocialInvite.profile_id == profile.id, SocialInvite.revoked_at.is_(None),
        SocialInvite.expires_at > datetime.now(timezone.utc),
    ).order_by(SocialInvite.created_at.desc()))).all()
    return [{"invite_id": row.id, "created_at": row.created_at, "expires_at": row.expires_at} for row in rows]


@social_router.delete("/invites/{invite_id}", status_code=204)
async def revoke_invite(invite_id: UUID, db: Db, user: User):
    profile = await require_profile(db, user.id)
    row = await db.scalar(select(SocialInvite).where(
        SocialInvite.id == invite_id, SocialInvite.profile_id == profile.id,
    ))
    if row is None:
        raise HTTPException(404, detail={"error": "social_invite_unavailable"})
    if row.revoked_at is None:
        row.revoked_at = datetime.now(timezone.utc)
        await db.commit()
    return Response(status_code=204)


@social_router.get("/invites/resolve/{token}", response_model=SocialProfileCard)
async def resolve_invite(token: str, db: Db, user: User):
    if len(token) != 43:
        raise HTTPException(404, detail={"error": "social_invite_unavailable"})
    profile_id = await db.scalar(select(SocialInvite.profile_id).where(
        SocialInvite.token_digest == digest_token(token), SocialInvite.revoked_at.is_(None),
        SocialInvite.expires_at > datetime.now(timezone.utc),
    ))
    if profile_id is None:
        raise HTTPException(404, detail={"error": "social_invite_unavailable"})
    return await profile_card(db, user.id, profile_id)


@router.get("/invite/{token}", response_class=HTMLResponse)
async def invite_page(token: str):
    return HTMLResponse(
        f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Приглашение в Eurith</title></head>
<body><main><h1>Приглашение в Eurith</h1>
<p>Откройте приглашение в приложении. Если Eurith ещё не установлен, установите его и снова откройте ссылку из сообщения.</p>
<a href="eurith:///invite/{escape(token, quote=True)}">Открыть Eurith</a>
</main></body></html>""",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/.well-known/assetlinks.json", include_in_schema=False)
async def android_association():
    import os

    fingerprints = [value.strip() for value in os.getenv("SOCIAL_ANDROID_SHA256", "").split(",") if value.strip()]
    if not fingerprints:
        raise HTTPException(404)
    return JSONResponse([{
        "relation": ["delegate_permission/common.handle_all_urls"],
        "target": {
            "namespace": "android_app",
            "package_name": os.getenv("SOCIAL_ANDROID_PACKAGE", "com.adept.tracker"),
            "sha256_cert_fingerprints": fingerprints,
        },
    }])
