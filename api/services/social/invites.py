import hashlib
import os
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.social.models import SocialInvite


def invite_origin() -> str:
    origin = urlsplit(os.getenv("SOCIAL_INVITE_ORIGIN", "").strip())
    if origin.scheme != "https" or not origin.hostname or origin.username or origin.password or (
        origin.path not in ("", "/") or origin.query or origin.fragment
    ):
        raise HTTPException(503, detail={"error": "social_invites_unavailable"})
    return f"https://{origin.netloc}"


def digest_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def issue_invite(db: AsyncSession, profile_id):
    origin = invite_origin()
    token = token_urlsafe(32)
    now = datetime.now(timezone.utc)
    row = SocialInvite(
        profile_id=profile_id, token_digest=digest_token(token),
        created_at=now, expires_at=now + timedelta(days=7),
    )
    db.add(row)
    await db.flush()
    return {"invite_id": row.id, "url": f"{origin}/invite/{token}", "expires_at": row.expires_at}
