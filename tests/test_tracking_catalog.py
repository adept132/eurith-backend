import pytest


def catalog():
    from api.services import exercise_catalog_tracking as service
    return service.load_tracking_catalog()


def test_seventeen_positions_do_not_create_seventeen_ids():
    entries = catalog()
    from api.services.exercise_catalog_tracking import validate_tracking_catalog
    assert validate_tracking_catalog(entries) == []
    assert len(entries) == 16
    assert sum(len(e.coverage_positions) for e in entries) == 17
    pullup = next(e for e in entries if e.catalog_key == 'pullup')
    assert {'bodyweight', 'added_weight', 'band_assistance'} <= set(pullup.profile.allowed_modes)
    gravitron = next(e for e in entries if e.catalog_key == 'assisted_pullup')
    assert gravitron.profile.allowed_modes == ('assistance_kg',)
    assert gravitron.catalog_key != pullup.catalog_key


def test_verified_patterns_survive_autotagger():
    from api.services.heuristics import HeuristicsEngine
    entries = {e.catalog_key: e for e in catalog()}
    plank = entries['forearm_plank']
    assert plank.action == 'core' and plank.profile.pattern_variant == 'anti_extension'
    for key, action, variant, kind in [
        ('side_plank', 'core', 'anti_lateral_flexion', 'static'),
        ('hang', 'hold', 'hanging', 'static'),
        ('wall_sit', 'squat', 'wall_supported', 'static'),
        ('farmer_carry', 'carry', 'farmer', 'dynamic'),
        ('suitcase_carry', 'carry', 'suitcase', 'dynamic'),
        ('sled_push', 'push', 'sled_push', 'dynamic'),
        ('sled_drag', 'pull', 'sled_drag', 'dynamic'),
    ]:
        entry = entries[key]
        assert (entry.action, entry.profile.pattern_variant, entry.profile.execution_kind) == (action, variant, kind)
        assert HeuristicsEngine.classify_exercise(entry.name, entry.main_muscle, tracking_profile=entry.profile.model_dump()) == {
            'action': entry.action, 'vector': entry.vector, 'laterality': entry.laterality,
        }


def test_forearms_survive_all_consumers():
    from api.services.muscle_keys import to_system_key
    from api.services.volume.measure import contribution
    from api.services.volume_calculator import calculate_volume_budget
    from api.services.readiness.params import JOINT_IMPACT
    assert to_system_key('Предплечья') == to_system_key('FOREARMS') == 'forearms'
    assert contribution('Предплечья', [], 1)['forearms'].effective == 1
    assert 'forearms' in JOINT_IMPACT['wrist'][0] and 'hold' in JOINT_IMPACT['wrist'][1]
    budget = calculate_volume_budget('beginner', ['forearms'])
    assert 'forearms' in budget.weekly_targets


def test_invalid_duplicate_catalog_key_is_reported():
    from api.services.exercise_catalog_tracking import validate_tracking_catalog
    entry = catalog()[0]
    assert any(i.code == 'duplicate_catalog_key' for i in validate_tracking_catalog([entry, entry]))


def test_specialized_equipment_is_explicit_and_searchable():
    from api.services.equipment import normalize_equipment, classify_bucket
    assert normalize_equipment('Гравитрон') == 'assisted_machine'
    assert normalize_equipment('Сани') == 'sled'
    assert classify_bucket(['assisted_machine']) == 'machine'


@pytest.mark.asyncio
async def test_apply_is_atomic_idempotent_and_preserves_custom_rows():
    import os
    from sqlalchemy import select
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
    from api.services.models import Exercise
    from api.services.exercise_catalog_tracking import apply_tracking_catalog
    url = make_url(os.environ['TEST_DATABASE_URL'])
    assert url.host in {'localhost', '127.0.0.1', '::1'} and url.database.startswith('eurith_p111_test')
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as db:
            async with db.begin():
                custom = Exercise(name='Task5 unrelated custom exercise', source='custom', category='custom',
                                  main_muscle_group='Предплечья', secondary_muscle_groups=[], equipment_needed=[], difficulty='beginner')
                db.add(custom)
                await db.flush()
                before = len(list((await db.execute(select(Exercise))).scalars()))
                preview = await apply_tracking_catalog(db, catalog(), dry_run=True)
                assert not preview.issues
                assert len(list((await db.execute(select(Exercise))).scalars())) == before
                first = await apply_tracking_catalog(db, catalog(), dry_run=False)
                second = await apply_tracking_catalog(db, catalog(), dry_run=False)
                assert not first.issues and not second.issues
                assert first.mappings == second.mappings
                assert not second.created and not second.updated
                assert len(second.unchanged) == 16
                assert custom.tracking_profile is None and custom.catalog_key is None
                assert len(list((await db.execute(select(Exercise))).scalars())) == before + len(first.created)
                await db.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_ambiguous_alias_never_merges_history_or_partial_writes():
    import os
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
    from api.services.models import Exercise
    from api.services.exercise_catalog_tracking import apply_tracking_catalog
    engine = create_async_engine(os.environ['TEST_DATABASE_URL'])
    try:
        async with AsyncSession(engine) as db:
            async with db.begin():
                # Duplicate identity candidates use distinct names: history must stay separate.
                entry = catalog()[0].model_copy(update={'name': 'Task5 ambiguous A', 'aliases': ('Task5 ambiguous B',)})
                for name in (entry.name, *entry.aliases):
                    db.add(Exercise(name=name, category='base', source='catalog', main_muscle_group='Грудь',
                                    secondary_muscle_groups=[], equipment_needed=[], difficulty='beginner'))
                await db.flush()
                for dry_run in (True, False):
                    report = await apply_tracking_catalog(db, [entry], dry_run=dry_run)
                    assert [i.code for i in report.issues] == ['ambiguous_identity']
                    assert not report.created and not report.updated
                await db.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_catalog_alias_search_retains_tracking_semantics():
    import os
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
    from api.services.exercise_catalog_tracking import apply_tracking_catalog
    from api.services.exercise_matcher import ExerciseMatcher
    engine = create_async_engine(os.environ['TEST_DATABASE_URL'])
    try:
        async with AsyncSession(engine) as db:
            async with db.begin():
                report = await apply_tracking_catalog(db, catalog(), dry_run=False)
                best, _ = await ExerciseMatcher.find_or_create_exercise(db, 0, 'Dead Hang')
                assert best and best['id'] == report.mappings['hang']
                assert best['tracking_profile']['metric'] == 'seconds'
                assert best['catalog_key'] == 'hang'
                await db.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_preserved_english_alias_row_is_searchable_by_canonical_russian_name():
    import os
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
    from api.services.models import Exercise
    from api.services.exercise_catalog_tracking import apply_tracking_catalog
    from api.services.exercise_matcher import ExerciseMatcher
    from api.services.exercise_search_service import ExerciseSearchService
    engine = create_async_engine(os.environ['TEST_DATABASE_URL'])
    try:
        async with AsyncSession(engine) as db:
            async with db.begin():
                entry = next(e for e in catalog() if e.catalog_key == 'hang')
                row = (await db.execute(select(Exercise).where(Exercise.catalog_key == entry.catalog_key))).scalar_one_or_none()
                if row is None:
                    row = Exercise(name='Dead Hang', category='base', source='catalog', main_muscle_group='Предплечья',
                                   secondary_muscle_groups=[], equipment_needed=[], difficulty='beginner')
                    db.add(row)
                else:
                    row.name = 'Dead Hang'
                    row.catalog_key = None
                    row.tracking_profile = None
                await db.flush()
                original_id = row.id
                report = await apply_tracking_catalog(db, [entry], dry_run=False)
                assert not report.issues and report.mappings['hang'] == original_id
                assert row.name == 'Dead Hang'
                best, _ = await ExerciseMatcher.find_or_create_exercise(db, 0, entry.name)
                assert best and best['id'] == original_id
                assert best['tracking_profile']['metric'] == 'seconds'
                # Both full catalog ORM and query-result dictionary paths export
                # this alias for offline search without renaming the stored row.
                await ExerciseSearchService.attach_aliases(db, 0, [row, best])
                assert entry.name in row.aliases and entry.name in best['aliases']
                assert 'Dead Hang' not in row.aliases
                await db.rollback()
    finally:
        await engine.dispose()
