from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db
from api.nutrition.admission import load_account
from api.nutrition.restaurant_catalog import search_restaurants
from api.nutrition.shared_catalog import search_shared_catalog
from api.services.app_user_service import get_current_app_user
from api.services.models import AppUser


router = APIRouter(prefix="/nutrition/v1", tags=["nutrition"])


@router.get("/catalog/search")
async def search_catalog(q: Annotated[str, Query(max_length=320, pattern=r"^[^\x00]*$")],
                         user: Annotated[AppUser, Depends(get_current_app_user)],
                         db: Annotated[AsyncSession, Depends(get_db)]):
    (await load_account(db, user.id)).require_ready()
    return {"items": await search_shared_catalog(db, q), "restaurant_items": await search_restaurants(db, q)}
