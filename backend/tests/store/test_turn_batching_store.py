"""In-memory run of the message-batching parity scenarios (see batching_cases.py)."""

import uuid

import pytest

from app.store.memory import InMemoryConversationStore
from tests.store.batching_cases import CASES, Case


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__)
async def test_parity_in_memory(case: Case) -> None:
    await case(InMemoryConversationStore(), f"+91{uuid.uuid4().int % 10**10:010d}")
