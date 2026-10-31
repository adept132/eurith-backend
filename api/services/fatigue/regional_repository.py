"""Immutable positive C normalization references; never progression settings."""
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Sequence
from uuid import UUID
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from api.services.models import ExerciseLoadReference
from api.schemas.exercise_tracking import P111_FATIGUE_MODEL_VERSION
from .regional import RegionalReference


@dataclass(frozen=True)
class ReferenceContext:
    exercise_source: str
    exercise_id: int
    physical_key: str
    model_version: str = P111_FATIGUE_MODEL_VERSION


@dataclass(frozen=True)
class ReferenceCandidate:
    value_kg: float
    source_set_uuid: UUID
    observed_at: datetime


def _reference(row):
    return RegionalReference(float(row.value_kg), row.source,row.observed_at,row.source_set_uuid,row.model_version,row.physical_key)


async def get_or_capture_reference(db, owner_id: int, context_key: ReferenceContext,
                                   observation: Sequence[ReferenceCandidate]) -> RegionalReference | None:
    """Capture from the FULL admitted compatible candidate history, not latest set.

    Caller must supply positive known accounting loads (no nominal band kg), from
    performed normal roots for this exact owner/exercise/physical/model context.
    Earliest (observed_at, UUID) wins, regardless of sequence order. Unique insert
    CAS freezes the first committed reference; late imports never rewrite it.
    Transaction/commit belongs to caller. An existing reference may be retrieved
    with an empty sequence. Single candidates must still be wrapped as history.
    """
    if not isinstance(observation, Sequence):
        raise TypeError('Full candidate history sequence required')
    context=dict(owner=owner_id, exercise_source=context_key.exercise_source,exercise_id=context_key.exercise_id,
                 physical_key=context_key.physical_key,model_version=context_key.model_version)
    query=select(ExerciseLoadReference).filter_by(**context)
    existing=(await db.execute(query)).scalar_one_or_none()
    if existing:
        return _reference(existing)
    candidates=[]
    for o in observation:
        if o.observed_at.tzinfo is None:
            raise ValueError('Observation date must be timezone aware')
        if isfinite(o.value_kg) and o.value_kg > 0:
            candidates.append(o)
    if not candidates:
        return None
    chosen=min(candidates,key=lambda o:(o.observed_at,o.source_set_uuid.int))
    await db.execute(insert(ExerciseLoadReference).values(**context,value_kg=chosen.value_kg,
        source='first_observation',source_set_uuid=chosen.source_set_uuid,observed_at=chosen.observed_at)
        .on_conflict_do_nothing(constraint='uq_exercise_load_reference_context'))
    return _reference((await db.execute(query)).scalar_one())


def sled_catalog_reference(catalog_key: str, physical_key: str,
                           model_version: str = P111_FATIGUE_MODEL_VERSION) -> RegionalReference | None:
    """Explicit version + exercise/basis scope, not a lookup by exercise name.

    The caller supplies a verified saved catalog identity and plates_only/steps
    profile. Current catalog metadata must never reinterpret a legacy snapshot.
    This scale prior describes added plates, without invented sled tare/friction.
    """
    if catalog_key not in {'sled_push','sled_drag'} or model_version != P111_FATIGUE_MODEL_VERSION:
        return None
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    entry = next(e for e in load_tracking_catalog() if e.catalog_key == catalog_key)
    prior = entry.regional_reference
    if (prior is None or prior.model_version != model_version or
            prior.metric != entry.profile.metric or prior.weight_basis != entry.profile.weight_basis):
        return None
    return RegionalReference(prior.value_kg,prior.source,prior.observed_at,None,model_version,physical_key)
