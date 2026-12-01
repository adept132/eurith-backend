from dataclasses import dataclass
from datetime import date, datetime, timezone
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.models import NutritionProfile, NutritionState
from api.nutrition.schemas import BirthDateRequest
from api.services.account_service import lock_active_account
from api.services.models import AppUserProfile


def age_on(birth_date: date, today: date) -> int:
    years = today.year - birth_date.year
    return years - ((today.month, today.day) < (birth_date.month, birth_date.day))


def is_adult(birth_date: date, today: date) -> bool:
    return age_on(birth_date, today) >= 18


def fail(status: int, code: str):
    raise HTTPException(status, {"code": code})


@dataclass
class Account:
    shared: AppUserProfile
    profile: NutritionProfile | None
    state: NutritionState | None
    today: date

    @property
    def access(self) -> str:
        if self.shared.birth_date is None:
            return "birth_date_required"
        if self.profile is None or self.profile.confirmed_birth_date_revision != self.shared.birth_date_revision:
            return "birth_date_confirmation_required"
        if not is_adult(self.shared.birth_date, self.today):
            return "underage"
        return "ready" if self.profile.mode is not None and self.state is not None else "setup_required"

    def require_ready(self):
        if self.access != "ready":
            fail(403, self.access)
        return self.state

    def require_adult(self) -> int:
        if self.access not in ("ready", "setup_required"):
            fail(403, self.access)
        return age_on(self.shared.birth_date, self.today)

    def verify_epoch(self, expected: UUID | None, *, legacy_without_epoch: bool = False) -> None:
        self.require_adult()
        # A legacy write cannot prove which generation it belongs to once the account has been reset.
        if expected is None and legacy_without_epoch and (self.state is None or self.state.reset_from_epoch is None):
            return
        if expected is None or self.state is None or self.state.epoch != expected:
            fail(409, "epoch_mismatch")

    def status(self) -> dict:
        access = self.access
        result = {"access": access, "birth_date_revision": self.shared.birth_date_revision}
        if access == "birth_date_confirmation_required":
            result["birth_date"] = self.shared.birth_date.isoformat()
        if access == "ready":
            result["mode"] = self.profile.mode
        if access in ("ready", "setup_required") and self.state is not None:
            result.update(protocol_version=1, schema_version=1, epoch=self.state.epoch,
                          current_seq=self.state.committed_seq, minimum_available_seq=0)
        return result


async def load_account(db: AsyncSession, user_id: int, *, write: bool = False) -> Account:
    # Keep account/profile/state in one lock order, including account deletion.
    await lock_active_account(db, user_id, write=write)
    profile_query = select(AppUserProfile).where(AppUserProfile.app_user_id == user_id)
    shared = (await db.scalars(profile_query.with_for_update(read=not write))).one()
    profile = await db.get(NutritionProfile, user_id, populate_existing=True)
    state = await db.get(NutritionState, user_id, populate_existing=True, with_for_update=write)
    return Account(shared, profile, state, datetime.now(timezone.utc).date())


def confirm_birth_date(db: AsyncSession, account: Account, request: BirthDateRequest):
    if (request.action == "confirm") != (request.birth_date is None):
        fail(422, "birth_date_invalid")
    saved = account.shared.birth_date
    try:
        desired = saved if request.birth_date is None else date.fromisoformat(request.birth_date)
    except ValueError:
        fail(422, "birth_date_invalid")
    if desired is None or desired > account.today:
        fail(422, "birth_date_invalid")

    revision = account.shared.birth_date_revision
    confirmation = account.profile.confirmed_birth_date_revision if account.profile else None
    if desired == saved and confirmation == revision:
        if request.expected_birth_date_revision == revision or (
            request.action != "confirm" and request.expected_birth_date_revision == revision - 1
        ):
            return
    if request.expected_birth_date_revision != revision:
        fail(409, "birth_date_revision_conflict")
    if request.action == "enter" and saved is not None or request.action == "correct" and saved is None:
        fail(409, "birth_date_revision_conflict")
    if saved != desired:
        account.shared.birth_date = desired
        account.shared.birth_date_revision += 1
    if account.profile is None:
        account.profile = NutritionProfile(app_user_id=account.shared.app_user_id)
        db.add(account.profile)
    account.profile.confirmed_birth_date_revision = account.shared.birth_date_revision


def setup_diary(db: AsyncSession, account: Account, *, mode: str = "diary_only"):
    account.require_adult()
    if account.profile.mode is None or mode != "diary_only":
        account.profile.mode = mode
    if account.state is None:
        account.state = NutritionState(app_user_id=account.shared.app_user_id, epoch=uuid4(), committed_seq=0)
        db.add(account.state)
