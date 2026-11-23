from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.admission import Account, fail, setup_diary
from api.nutrition.ledger import KINDS, append_documents, day_document, document, nutrient_payload
from api.nutrition.models import NutritionDay, NutritionGoalRevision
from api.nutrition.schemas import DayStatusRequest, ManualTargetsRequest


async def current_goal(db: AsyncSession, owner: int) -> NutritionGoalRevision | None:
    goals = await db.scalars(select(NutritionGoalRevision).where(
        NutritionGoalRevision.app_user_id == owner
    ).order_by(NutritionGoalRevision.revision.desc()).limit(1))
    return goals.first()


def goal_payload(goal: NutritionGoalRevision) -> dict:
    result = {"id": str(goal.id), "revision": goal.revision, "effective_date": goal.effective_date.isoformat(),
              "targets": nutrient_payload({key: getattr(goal, key) for key in KINDS})}
    if goal.source is not None:
        result.update(source=goal.source, program=goal.program)
    return result


def profile_document(account: Account, goal: NutritionGoalRevision | None) -> dict:
    return document("profile", "profile", goal.revision + 1 if goal is not None else 1, {
        "mode": account.profile.mode,
        "active_goal_plan_id": str(goal.id) if goal is not None else None,
    })


async def account_status(db: AsyncSession, account: Account) -> dict:
    result = account.status()
    if result.get("mode") in ("manual", "guided"):
        owner = account.shared.app_user_id
        goal = await current_goal(db, owner)
        if goal is not None:
            result["goal"] = goal_payload(goal)
            cutoff = account.today - timedelta(days=30)
            owned = select(NutritionGoalRevision).where(NutritionGoalRevision.app_user_id == owner)
            preceding = (await db.scalars(owned.where(NutritionGoalRevision.effective_date < cutoff).order_by(
                NutritionGoalRevision.effective_date.desc(), NutritionGoalRevision.revision.desc(),
            ).limit(1))).first()
            revisions = (await db.scalars(owned.where(NutritionGoalRevision.effective_date >= cutoff).order_by(
                NutritionGoalRevision.effective_date, NutritionGoalRevision.revision,
            ))).all()
            result["goal_history"] = [goal_payload(plan) for plan in ([preceding] if preceding else []) + list(revisions)]
    return result


async def set_manual_targets(db: AsyncSession, account: Account, request: ManualTargetsRequest) -> NutritionGoalRevision:
    return await save_goal(db, account, expected_revision=request.expected_revision, effective_date=request.effective_date,
                           targets={key: Decimal(value) for key, value in request.targets.model_dump().items()})


async def save_goal(db: AsyncSession, account: Account, *, expected_revision: int, effective_date: date,
                    targets: dict[str, Decimal], source: str | None = None, program: dict | None = None,
                    extra_documents: list[dict] | None = None) -> NutritionGoalRevision:
    account.require_adult()
    owner = account.shared.app_user_id
    previous = await current_goal(db, owner)
    revision = previous.revision if previous is not None else 0
    if expected_revision != revision:
        fail(409, "goal_revision_conflict")
    if (not extra_documents and previous is not None and previous.effective_date == effective_date
            and previous.source == source and previous.program == program
            and all(getattr(previous, key) == value for key, value in targets.items())):
        return previous
    setup_diary(db, account, mode="guided" if source is not None else "manual")
    goal = NutritionGoalRevision(app_user_id=owner, id=uuid4(), revision=revision + 1,
                                 effective_date=effective_date, source=source, program=program, **targets)
    db.add(goal)
    append_documents(db, account.require_ready(), [profile_document(account, goal), *(extra_documents or [])])
    return goal


async def set_day_status(db: AsyncSession, account: Account, diary_date: date, request: DayStatusRequest) -> dict:
    state = account.require_ready()
    day = await db.get(NutritionDay, {"app_user_id": state.app_user_id, "diary_date": diary_date})
    revision = day.revision if day is not None else 0
    if request.expected_revision != revision:
        fail(409, "day_revision_conflict")
    if day is None:
        day = NutritionDay(app_user_id=state.app_user_id, diary_date=diary_date, status=request.status, revision=1)
        db.add(day)
    elif day.status == request.status:
        return day_document(day)
    else:
        day.status = request.status
        day.revision += 1
    result = day_document(day)
    append_documents(db, state, [result])
    return result
