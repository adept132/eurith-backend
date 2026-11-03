from types import SimpleNamespace
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from api.services import carry_over


@pytest.mark.asyncio
async def test_unscheduled_source_raises_a_domain_error_instead_of_an_unhandled_value_error():
    db = Mock()
    db.execute = AsyncMock(return_value=Mock(scalar_one_or_none=lambda: SimpleNamespace(
        status='finished', calendar_day_id=None, training_block_id=None)))
    with pytest.raises(carry_over.CarryOverWorkflowError):
        await carry_over.preview_carry_over(db, 1, 2, {3: 2}, datetime.now(timezone.utc))
