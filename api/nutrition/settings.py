from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.admission import Account, fail, setup_diary
from api.nutrition.ledger import KINDS, append_documents, day_document, document, nutrient_payload
from api.nutrition.models import NutritionDay, NutritionGoalRevision
from api.nutrition.schemas import DayStatusRequest, ManualTargetsRequest, diary_zone
from api.services.models import SharedPhysicalGoal
from api.services.physical_goal_service import physical_goal_payload, require_physical_goal_revision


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
    owner = account.shared.app_user_id
    if result["access"] == "ready":
        shared_goal = await db.get(SharedPhysicalGoal, owner)
        reviewed = account.profile.physical_goal_reviewed_revision
        linked = shared_goal is not None and shared_goal.title is not None and reviewed is not None
        result["physical_goal"] = {
            **physical_goal_payload(shared_goal),
            "linked": linked,
            "review_required": linked and reviewed != shared_goal.revision,
        }
    if result.get("mode") in ("manual", "guided"):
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


async def set_physical_goal_link(db: AsyncSession, account: Account, linked: bool, expected_revision: int) -> None:
    account.require_ready()
    owner = account.shared.app_user_id
    goal = await db.get(SharedPhysicalGoal, owner)
    require_physical_goal_revision(goal, expected_revision)
    if not linked:
        account.profile.physical_goal_reviewed_revision = None
    elif goal is None or goal.title is None or await current_goal(db, owner) is None:
        fail(409, "physical_goal_link_unavailable")
    elif account.profile.physical_goal_reviewed_revision is None:
        account.profile.physical_goal_reviewed_revision = goal.revision


async def require_physical_goal_review(db: AsyncSession, account: Account, expected_revision: int) -> None:
    account.require_ready()
    goal = await db.get(SharedPhysicalGoal, account.shared.app_user_id)
    require_physical_goal_revision(goal, expected_revision)
    reviewed = account.profile.physical_goal_reviewed_revision
    if goal is None or goal.title is None or reviewed is None or reviewed == goal.revision:
        fail(409, "physical_goal_review_required")


async def set_manual_targets(db: AsyncSession, account: Account, request: ManualTargetsRequest) -> NutritionGoalRevision:
    return await save_goal(db, account, expected_revision=request.expected_revision, effective_date=request.effective_date,
                           targets={key: Decimal(value) for key, value in request.targets.model_dump().items()},
                           physical_goal_revision=request.physical_goal_revision, timezone=request.timezone)


async def save_goal(db: AsyncSession, account: Account, *, expected_revision: int, effective_date: date,
                    targets: dict[str, Decimal], source: str | None = None, program: dict | None = None,
                    extra_documents: list[dict] | None = None, physical_goal_revision: int | None = None,
                    timezone: str = "UTC") -> NutritionGoalRevision:
    account.require_adult()
    owner = account.shared.app_user_id
    previous = await current_goal(db, owner)
    revision = previous.revision if previous is not None else 0
    if physical_goal_revision is not None:
        await require_physical_goal_review(db, account, physical_goal_revision)
    if expected_revision != revision:
        fail(409, "goal_revision_conflict")
    if physical_goal_revision is not None:
        # Preserve today's targets and avoid an earlier decision taking effect after this one.
        today = datetime.now(diary_zone(timezone)).date()
        last_scheduled = await db.scalar(select(func.max(NutritionGoalRevision.effective_date)).where(
            NutritionGoalRevision.app_user_id == owner,
        ))
        if effective_date <= today or (last_scheduled is not None and effective_date < last_scheduled):
            fail(422, "physical_goal_effective_date_invalid")
        account.profile.physical_goal_reviewed_revision = physical_goal_revision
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
