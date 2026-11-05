from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
from typing import Literal

from api.services.app_user_service import get_current_app_user
from api.services.models import AppUser
from api.services.update_access import preview_allowed

router = APIRouter(prefix="/updates", tags=["updates"])


class UpdateAccessResponse(BaseModel):
    account_uid: str
    allowed: bool
    preview_channel: Literal["preview"] = "preview"


@router.get("/access", response_model=UpdateAccessResponse)
async def get_update_access(
    response: Response,
    user: AppUser = Depends(get_current_app_user),
) -> UpdateAccessResponse:
    response.headers["Cache-Control"] = "no-store"
    return UpdateAccessResponse(account_uid=user.firebase_uid, allowed=preview_allowed(user))
