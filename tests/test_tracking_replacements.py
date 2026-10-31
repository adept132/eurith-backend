import json
from pathlib import Path
from api.services.exercise_tracking.replacements import replacement_score, replacement_sort_key

fixture = json.loads((Path(__file__).parent/'fixtures/tracking_replacements.json').read_text())

def test_movement_match_dominates_new_bonuses():
    source=fixture['source']
    assert replacement_score(source,fixture['candidates'][1]).total > replacement_score(source,fixture['candidates'][0]).total

def test_unknown_and_not_applicable_score_zero():
    for value in ('unknown','not_applicable',None,''):
        source=dict(action=value,vector=value,laterality=value,tracking_profile=dict(metric=value,execution_kind=value,pattern_variant=value))
        assert replacement_score(source,source).total==0

def test_shared_golden_order():
    candidates=sorted(fixture['candidates'],key=lambda c:replacement_sort_key(fixture['source'],c))
    assert [c['id'] for c in candidates]==fixture['expected_ids']
    assert [replacement_score(fixture['source'],c).total for c in candidates]==fixture['expected_scores']
