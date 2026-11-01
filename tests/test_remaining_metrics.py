"""Concrete remaining-family boundaries; same inputs/expectations as mobile."""
import json
from pathlib import Path
import pytest
from api.services.progression.metric_types import MetricContext
from api.services.progression.metric_engine import plan_metric_positions

CASES = json.loads((Path(__file__).parent / 'fixtures/remaining_metrics_acceptance.json').read_text())

@pytest.mark.parametrize('case', CASES, ids=lambda c: c['name'])
def test_remaining_metric_acceptance(case):
    result = plan_metric_positions(MetricContext.model_validate(case['context'])).sets[0]
    assert result.reason_code == case['expected']['reason_code']
    assert (result.target.value if result.target else None) == case['expected']['value']
    assert (result.target.load.model_dump(mode='json', exclude_none=True) if result.target else None) == case['expected']['load']
