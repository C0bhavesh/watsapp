import pytest
from cryptography.fernet import Fernet


@pytest.fixture
def master_key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
def settings(master_key: str):
    from app.config.settings import Settings

    return Settings(app_master_key=master_key)


@pytest.fixture(autouse=True)
def _instant_debounce(monkeypatch: pytest.MonkeyPatch) -> None:
    """Burst batching debounces 3 s per turn (app/core/turn_batching.py); every run_turn test
    in the suite would otherwise really wait. Tests that exercise the debounce patch
    turn_batching._sleep / _clock again themselves (their patch is applied after this one, so
    it wins)."""
    from app.core import turn_batching

    async def _no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(turn_batching, "_sleep", _no_sleep)
