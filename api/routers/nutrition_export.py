from datetime import datetime, timezone

from fastapi import APIRouter, Response
from sqlalchemy import select

from api.nutrition.admission import load_account
from api.nutrition.models import NutritionGoalRevision
from api.nutrition.restore import snapshot_documents
from api.nutrition.settings import goal_payload
from api.routers.nutrition import CurrentUser, Database


router = APIRouter(prefix="/nutrition/v1", tags=["nutrition"])


@router.get("/export")
async def export_nutrition(user: CurrentUser, db: Database, response: Response):
    # The shared account lock keeps the snapshot and its history on the same revision.
    account = await load_account(db, user.id)
    account.require_ready()
    documents = await snapshot_documents(db, account)
    goals = await db.scalars(select(NutritionGoalRevision).where(
        NutritionGoalRevision.app_user_id == user.id,
    ).order_by(NutritionGoalRevision.revision))
    response.headers["Cache-Control"] = "no-store"
    return {
        "schema_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "documents": [item for item in documents if not item["payload"].get("deleted")],
        "goal_history": [goal_payload(goal) for goal in goals],
    }
