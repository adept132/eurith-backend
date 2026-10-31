import json
from pathlib import Path
from copy import deepcopy
import pytest
from pydantic import ValidationError
from api.schemas.exercises import CustomExerciseCreate
from api.services.csv_export import iter_csv, columns_for
from api.services.csv_import import parse_csv, CsvParseError


def fact():
    return deepcopy(json.loads(Path('tests/fixtures/p111_tracking_golden.json').read_text())['valid']['success_30']['snapshot'])


def test_custom_metric_requires_explicit_profile():
    with pytest.raises(ValidationError):
        CustomExerciseCreate(name='Unknown carry', main_muscle_group='Грудь')
    profile = fact()['profile']
    profile.update(source='user_confirmed', weight_basis='per_implement', implement_count=2)
    assert CustomExerciseCreate(name='Unknown', main_muscle_group='Грудь', tracking_profile=profile).tracking_profile.implement_count == 2
    profile.update(metric='steps', weight_basis='total', implement_count=None)
    with pytest.raises(ValidationError, match='implement_count'):
        CustomExerciseCreate(name='Unknown carry',main_muscle_group='Грудь',tracking_profile=profile)
    profile['implement_count']=2
    with pytest.raises(ValidationError, match='per_implement'):
        CustomExerciseCreate(name='Two implements',main_muscle_group='Грудь',tracking_profile=profile)
    profile['weight_basis']='per_implement'
    assert CustomExerciseCreate(name='Two implements',main_muscle_group='Грудь',tracking_profile=profile).tracking_profile.implement_count==2
    profile.update(weight_basis='plates_only',implement_count=None)
    assert CustomExerciseCreate(name='Sled',main_muscle_group='Грудь',tracking_profile=profile).tracking_profile.weight_basis=='plates_only'


def test_versioned_roundtrip_keeps_semantics():
    snapshot = fact()
    row = {'Date':'2026-10-30 12:00:00', 'Exercise Name':'Unknown', 'Set Order':'1',
           'format_version':'2', 'performance_snapshot_json':json.dumps(snapshot),
           'set_source_uuid':'00000000-0000-4000-8000-000000000099'}
    parsed = parse_csv(''.join(iter_csv([row], columns_for('full'))))
    assert parsed.workouts[0].exercises[0].sets[0].performance_snapshot == snapshot
    assert parsed.workouts[0].exercises[0].sets[0].client_uuid == row['set_source_uuid']


def test_unsafe_export_rejects_silent_loss():
    with pytest.raises(ValueError, match='unsupported_tracking_export'):
        ''.join(iter_csv([{'performance_snapshot_json':json.dumps(fact())}], columns_for('strong')))


def test_unsupported_import_version_rejected():
    row = {'Date':'2026-10-30', 'Exercise Name':'Unknown', 'Set Order':'1', 'Reps':'5', 'format_version':'99'}
    with pytest.raises(CsvParseError, match='unsupported_tracking_format'):
        parse_csv(''.join(iter_csv([row], columns_for('full'))))


def test_ambiguous_old_import_stays_raw():
    from api.services import csv_import
    raw = {'Weight':'-10','Reps':'8','Seconds':'30'}
    value = csv_import.parse_tracking_import(raw, None)
    assert value.raw == raw and value.performance_snapshot is None
    assert 'negative_legacy_weight' in value.reasons


def test_classifier_suggestion_is_inferred_even_for_catalog_name():
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from api.services.exercise_classifier import classify
    suggestion=classify(load_tracking_catalog()[0].name)
    assert suggestion['source']=='inferred'
    assert suggestion['tracking_profile_suggestion']['source']=='inferred'
