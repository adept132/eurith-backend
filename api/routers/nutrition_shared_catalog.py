import os
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_current_firebase_claims, get_db
from api.nutrition.admission import fail, load_account
from api.nutrition.catalog_review import (
    FragmentKind, QueueStatus, ReviewDecision, list_fragments, read_fragment, resolve_variant, review_queue,
)
from api.nutrition.restaurant_catalog import search_restaurants
from api.nutrition.shared_catalog import search_shared_catalog
from api.services.app_user_service import get_current_app_user
from api.services.models import AppUser


router = APIRouter(prefix="/nutrition/v1", tags=["nutrition"])
Database = Annotated[AsyncSession, Depends(get_db)]


def catalog_reviewer(claims: Annotated[dict, Depends(get_current_firebase_claims)]) -> str:
    uid = claims.get("uid")
    allowed = {value.strip() for value in os.getenv("NUTRITION_CATALOG_REVIEWER_UIDS", "").split(",") if value.strip()}
    if not isinstance(uid, str) or uid not in allowed:
        fail(403, "catalog_review_forbidden")
    return uid


CatalogReviewer = Annotated[str, Depends(catalog_reviewer)]


@router.get("/catalog/search")
async def search_catalog(q: Annotated[str, Query(max_length=320, pattern=r"^[^\x00]*$")],
                         user: Annotated[AppUser, Depends(get_current_app_user)],
                         db: Annotated[AsyncSession, Depends(get_db)]):
    (await load_account(db, user.id)).require_ready()
    return {"items": await search_shared_catalog(db, q), "restaurant_items": await search_restaurants(db, q)}


@router.get("/catalog/review")
async def get_review_queue(response: Response, _reviewer: CatalogReviewer, db: Database,
                           status: QueueStatus = "pending", after: UUID | None = None,
                           limit: Annotated[int, Query(ge=1, le=50)] = 20):
    response.headers["Cache-Control"] = "no-store"
    return await review_queue(db, status, limit, after)


@router.post("/catalog/review/variants/{variant_id}/resolve")
async def post_review_decision(variant_id: UUID, body: ReviewDecision, response: Response,
                               reviewer: CatalogReviewer, db: Database):
    result = await resolve_variant(db, variant_id, reviewer, body)
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/catalog/review/variants/{variant_id}/fragments")
async def get_review_fragments(variant_id: UUID, response: Response, _reviewer: CatalogReviewer, db: Database,
                               limit: Annotated[int, Query(ge=1, le=50)] = 20,
                               offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0):
    response.headers["Cache-Control"] = "no-store"
    return await list_fragments(db, variant_id, limit, offset)


@router.get("/catalog/review/variants/{variant_id}/fragments/{scan_id}/{evidence_id}/{kind}")
async def get_review_fragment(variant_id: UUID, scan_id: UUID, evidence_id: UUID, kind: FragmentKind,
                              _reviewer: CatalogReviewer, db: Database):
    content = await read_fragment(db, variant_id, scan_id, evidence_id, kind)
    return Response(content, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
