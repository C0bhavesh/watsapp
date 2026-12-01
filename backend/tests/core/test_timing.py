import asyncio
import logging

import pytest

from app.core.timing import timed


async def test_timed_logs_label_and_ms(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="app.core.timing"):
        async with timed("load_controls"):
            await asyncio.sleep(0)
    records = [r for r in caplog.records if r.name == "app.core.timing"]
    assert len(records) == 1
    assert "turn_timing step=load_controls ms=" in records[0].getMessage()


async def test_timed_logs_on_exception_and_reraises(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="app.core.timing"):
        with pytest.raises(ValueError):
            async with timed("agent_run"):
                raise ValueError("boom")
    # The step is still timed+logged even when the wrapped work raises.
    assert "turn_timing step=agent_run ms=" in caplog.text


async def test_timed_message_carries_only_label_and_integer_ms(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The helper only ever receives a static label, so no message text / phone can leak.
    secret_phone = "+919999999999"
    with caplog.at_level(logging.INFO, logger="app.core.timing"):
        async with timed("send_text"):
            await asyncio.sleep(0)
    msg = caplog.records[-1].getMessage()
    assert secret_phone not in msg
    ms_token = msg.split("ms=")[1]
    assert ms_token.isdigit()
