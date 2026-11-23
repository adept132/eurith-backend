from datetime import date, datetime
from uuid import UUID

from sqlalchemy import Boolean, Date, DateTime, Integer, String, UniqueConstraint, Uuid, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from api.nutrition.ledger import document
from api.nutrition.models import NutritionState, Owner
from api.services.models import Base


class NutritionAdjustmentDecision(Owner, Base):
    __tablename__ = 'nutrition_adjustment_decisions'
    epoch: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    proposal_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))
    scope_date: Mapped[date] = mapped_column(Date)
    goal_revision: Mapped[int] = mapped_column(Integer)
    accepted: Mapped[bool] = mapped_column(Boolean)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    proposal: Mapped[dict] = mapped_column(JSONB)
    evidence: Mapped[dict] = mapped_column(JSONB)
    __table_args__ = (UniqueConstraint('app_user_id', 'epoch', 'kind', 'scope_date',
                                       name='uq_nutrition_adjustment_decision_scope'),)


def adjustment_document(decision: NutritionAdjustmentDecision) -> dict:
    return document('adjustment', decision.proposal_id, 1, {
        'kind': decision.kind, 'scope_date': decision.scope_date.isoformat(),
        'decided_at': decision.decided_at.isoformat(), 'accepted': decision.accepted,
        'rules_version': decision.evidence['rules_version'], 'proposal': decision.proposal,
    })


async def adjustment_documents(db, state: NutritionState) -> list[dict]:
    decisions = await db.scalars(select(NutritionAdjustmentDecision).where(
        NutritionAdjustmentDecision.app_user_id == state.app_user_id,
        NutritionAdjustmentDecision.epoch == state.epoch,
    ).order_by(NutritionAdjustmentDecision.decided_at, NutritionAdjustmentDecision.proposal_id))
    return [adjustment_document(decision) for decision in decisions]
