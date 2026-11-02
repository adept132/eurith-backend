"""Reviewed P1-11 catalog. Identity matching never uses deployment-specific IDs."""
import json
from functools import lru_cache
from pathlib import Path
from typing import Sequence, Literal
from pydantic import BaseModel, Field, ConfigDict, AwareDatetime
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from api.schemas.exercise_tracking import TrackingProfile
from api.services.exercise_pattern_tags import ExerciseAction, ExerciseVector, ExerciseLaterality


class CatalogRegionalReference(BaseModel):
    """Scale prior; never an initial user load or exercise prescription."""
    model_config = ConfigDict(extra='forbid', frozen=True, allow_inf_nan=False)
    value_kg: float = Field(gt=0)
    model_version: str
    source: str = Field(min_length=1)
    observed_at: AwareDatetime
    metric: Literal['steps']
    weight_basis: Literal['plates_only']


class CatalogTrackingEntry(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    catalog_key: str = Field(min_length=1)
    existing_id_hint: int | None = None
    name: str
    aliases: tuple[str, ...] = ()
    coverage_positions: tuple[str, ...]
    profile: TrackingProfile
    action: ExerciseAction
    vector: ExerciseVector
    laterality: ExerciseLaterality
    main_muscle: str
    secondary_muscles: tuple[str, ...]
    fatigue_tier: int = Field(ge=1, le=3)
    systemic_cost: float = Field(ge=0, le=1)
    axial: bool
    superset_policy: Literal['standard', 'avoid_shared_grip']
    media_family_key: str | None = None
    regional_reference: CatalogRegionalReference | None = None


class CatalogIssue(BaseModel):
    catalog_key: str
    code: str


class CatalogApplyReport(BaseModel):
    dry_run: bool
    created: list[str] = Field(default_factory=list)
    updated: list[str] = Field(default_factory=list)
    unchanged: list[str] = Field(default_factory=list)
    mappings: dict[str, int | None] = Field(default_factory=dict)
    issues: list[CatalogIssue] = Field(default_factory=list)


@lru_cache(maxsize=1)
def load_tracking_catalog() -> tuple[CatalogTrackingEntry, ...]:
    path = Path(__file__).parents[1] / 'data' / 'p111_exercises.json'
    return tuple(CatalogTrackingEntry.model_validate(e) for e in json.loads(path.read_text(encoding='utf-8')))


def validate_tracking_catalog(entries: Sequence[CatalogTrackingEntry]) -> list[CatalogIssue]:
    from api.services.muscle_keys import to_system_key
    issues, keys, positions, names = [], set(), set(), set()
    for entry in entries:
        def issue(code):
            issues.append(CatalogIssue(catalog_key=entry.catalog_key, code=code))
        if entry.catalog_key in keys:
            issue('duplicate_catalog_key')
        keys.add(entry.catalog_key)
        for position in entry.coverage_positions:
            if position in positions:
                issue('duplicate_coverage_position')
            positions.add(position)
        for name in (entry.name, *entry.aliases):
            if name.casefold() in names:
                issue('duplicate_alias')
            names.add(name.casefold())
        if any(to_system_key(m) is None for m in (entry.main_muscle, *entry.secondary_muscles)):
            issue('unknown_muscle')
        if not entry.profile.regional_profile.known and entry.profile.regional_profile.regions:
            issue('unknown_regional_profile_has_values')
    return issues


def verified_entry(*, name: str, profile=None) -> CatalogTrackingEntry | None:
    for entry in load_tracking_catalog():
        if name.casefold().strip() in {s.casefold() for s in (entry.name, *entry.aliases)}:
            if profile is None or (profile.get('source') == entry.profile.source and profile.get('revision') == entry.profile.revision):
                return entry
    return None


def _equipment_codes(profile):
    from api.services.gym_selection import requirement_groups, _get
    return list(dict.fromkeys(_get(item, 'code') for group in requirement_groups(profile) for item in group))


async def apply_tracking_catalog(db: AsyncSession, entries: Sequence[CatalogTrackingEntry], *, dry_run: bool) -> CatalogApplyReport:
    from api.services.models import Exercise
    report = CatalogApplyReport(dry_run=dry_run, issues=validate_tracking_catalog(entries))
    if report.issues:
        return report
    # Serialize even an initially empty catalog; never partially resolve ambiguity.
    await db.execute(text("SELECT pg_advisory_xact_lock(111, 5)"))
    rows = list((await db.execute(select(Exercise).with_for_update())).scalars())
    assignments, claimed = [], set()
    for entry in entries:
        aliases = {s.casefold() for s in (entry.name, *entry.aliases)}
        candidates = [r for r in rows if r.app_user_id is None and r.source != 'custom' and
                      (r.catalog_key == entry.catalog_key or r.name.casefold() in aliases)]
        collisions = [r for r in rows if r.name.casefold() in aliases and (r.app_user_id is not None or r.source == 'custom')]
        if len(candidates) > 1 or (not candidates and collisions) or any(r.id in claimed or r.catalog_key not in (None, entry.catalog_key) for r in candidates):
            report.issues.append(CatalogIssue(catalog_key=entry.catalog_key, code='ambiguous_identity'))
            continue
        row = candidates[0] if candidates else None
        if row:
            claimed.add(row.id)
        report.mappings[entry.catalog_key] = row.id if row else None
        assignments.append((entry, row))
    if report.issues:
        return report
    for entry, row in assignments:
        values = dict(catalog_key=entry.catalog_key, tracking_profile=entry.profile.model_dump(mode='json'),
                      action=entry.action, vector=entry.vector, laterality=entry.laterality,
                      main_muscle_group=entry.main_muscle, secondary_muscle_groups=list(entry.secondary_muscles),
                      equipment_needed=_equipment_codes(entry.profile), fatigue_tier=entry.fatigue_tier)
        if row is None:
            report.created.append(entry.catalog_key)
            if not dry_run:
                row = Exercise(name=entry.name, category='base', difficulty='beginner', source='default', **values)
                db.add(row)
        elif all(getattr(row, key) == value for key, value in values.items()):
            report.unchanged.append(entry.catalog_key)
        else:
            report.updated.append(entry.catalog_key)
            if not dry_run:
                for key, value in values.items():
                    setattr(row, key, value)
        if not dry_run:
            await db.flush()
            report.mappings[entry.catalog_key] = row.id
    return report
