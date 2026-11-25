import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.services.circuit_engine import summarize_fixed_rounds

FIXTURES = json.loads((Path(__file__).parent / "fixtures/p112_circuit_golden.json").read_text())


@pytest.mark.parametrize("case", FIXTURES, ids=lambda case: case["name"])
def test_fixed_rounds(case):
    members = [
        (member, [SimpleNamespace(**row) for row in rows], target)
        for member, rows, target in zip(("a", "b"), case["rows"], case.get("targets", (None, None)))
    ]
    summary = summarize_fixed_rounds(members, case.get("planned_rounds"), case["skips"])
    assert summary.completed_rounds == case["completed"]
    assert summary.current_round == case["current"]
