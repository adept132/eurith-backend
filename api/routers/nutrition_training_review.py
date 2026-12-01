from datetime import date, datetime, timedelta

from fastapi import APIRouter, Response
from pydantic import StrictBool

from api.nutrition import training_review
from api.nutrition.admission import fail, load_account
from api.nutrition.schemas import CalendarDate, ExpectedRevision, TimeZoneName, WireModel, diary_zone
from api.routers.nutrition import CurrentUser, Database, NutritionEpoch


router = APIRouter(prefix="/nutrition/v1/training-review", tags=["nutrition"])


class ConnectionRequest(WireModel):
    enabled: StrictBool
    expected_revision: ExpectedRevision


@router.put("/connection")
async def set_connection(body: ConnectionRequest, user: CurrentUser, db: Database, response: Response,
                         epoch: NutritionEpoch = None):
    account = await load_account(db, user.id, write=True)
    account.require_ready()
    account.verify_epoch(epoch)
    profile = account.profile
    if body.expected_revision != profile.training_review_revision:
        fail(409, "training_review_revision_conflict")
    if profile.training_review_enabled != body.enabled:
        profile.training_review_enabled = body.enabled
        profile.training_review_revision += 1
    result = {"enabled": profile.training_review_enabled, "revision": profile.training_review_revision}
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("")
async def get_training_review(user: CurrentUser, db: Database, response: Response,
                              end_date: CalendarDate | None = None, timezone: TimeZoneName = "UTC"):
    account = await load_account(db, user.id)
    state = account.require_ready()
    try:
        zone = diary_zone(timezone)
    except ValueError:
        fail(422, "training_review_timezone_invalid")
    today = datetime.now(zone).date()
    end = end_date or today
    if not date.min + timedelta(days=training_review.WINDOW_DAYS) <= end <= today:
        fail(422, "training_review_window_invalid")
    enabled = account.profile.training_review_enabled
    report = await training_review.build_report(db, state, end, zone) if enabled else None
    response.headers["Cache-Control"] = "no-store"
    return {"enabled": enabled, "revision": account.profile.training_review_revision, "report": report}
