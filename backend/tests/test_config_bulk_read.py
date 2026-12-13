from collections.abc import Sequence

import pytest

from app.admin.controls import load_controls
from app.channels.whatsapp_config import WhatsAppConfig, load_whatsapp_config
from app.config.crypto import SecretVault, VaultError
from app.config.service import ConfigService
from app.store.memory import InMemoryConfigRepo


class _SpyRepo:
    """Structural ConfigRepo double counting single-key vs bulk reads."""

    def __init__(self, data: dict[str, str]) -> None:
        self._data = dict(data)
        self.get_calls = 0
        self.get_many_calls = 0

    async def get(self, key: str) -> str | None:
        self.get_calls += 1
        return self._data.get(key)

    async def set(self, key: str, value: str) -> None:
        self._data[key] = value

    async def get_many(self, keys: Sequence[str]) -> dict[str, str]:
        self.get_many_calls += 1
        return {k: self._data[k] for k in keys if k in self._data}


class _FakeConn:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows
        self.fetch_calls: list[tuple[str, tuple[object, ...]]] = []

    async def fetch(self, sql: str, *args: object) -> list[dict[str, object]]:
        self.fetch_calls.append((sql, args))
        return self.rows


class _FakeAcquire:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    async def __aenter__(self) -> _FakeConn:
        return self._conn

    async def __aexit__(self, *_: object) -> bool:
        return False


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def acquire(self) -> _FakeAcquire:
        return _FakeAcquire(self._conn)


# --- repo-level get_many ---


async def test_inmemory_get_many_returns_only_present_keys() -> None:
    repo = InMemoryConfigRepo()
    await repo.set("a", "1")
    await repo.set("b", "2")
    assert await repo.get_many(["a", "b", "missing"]) == {"a": "1", "b": "2"}


async def test_inmemory_get_many_empty_keys() -> None:
    assert await InMemoryConfigRepo().get_many([]) == {}


async def test_postgres_get_many_uses_one_any_query() -> None:
    from app.store.postgres import PostgresConfigRepo

    conn = _FakeConn([{"key": "a", "value": "1"}, {"key": "b", "value": "2"}])
    repo = PostgresConfigRepo(_FakePool(conn))  # type: ignore[arg-type]

    result = await repo.get_many(["a", "b", "c"])

    assert result == {"a": "1", "b": "2"}
    assert len(conn.fetch_calls) == 1
    sql = " ".join(conn.fetch_calls[0][0].split())
    assert "WHERE key = ANY($1" in sql
    assert conn.fetch_calls[0][1] == (["a", "b", "c"],)


# --- service-level get_many_plain / get_many_secret ---


async def test_get_many_plain_passthrough(master_key: str) -> None:
    svc = ConfigService(InMemoryConfigRepo(), SecretVault(master_key))
    await svc.set_plain("x", "1")
    assert await svc.get_many_plain(["x", "y"]) == {"x": "1"}


async def test_get_many_secret_decrypts_present_keys(master_key: str) -> None:
    svc = ConfigService(InMemoryConfigRepo(), SecretVault(master_key))
    await svc.set_secret("s1", "secret-one")
    await svc.set_secret("s2", "secret-two")
    assert await svc.get_many_secret(["s1", "s2", "absent"]) == {
        "s1": "secret-one",
        "s2": "secret-two",
    }


async def test_get_many_secret_raises_vaulterror_on_corrupt(master_key: str) -> None:
    repo = InMemoryConfigRepo()
    svc = ConfigService(repo, SecretVault(master_key))
    await repo.set("s1", "not-a-valid-fernet-token")
    with pytest.raises(VaultError):
        await svc.get_many_secret(["s1"])


# --- load_controls: one bulk read, no per-key reads ---


async def test_load_controls_uses_a_single_bulk_read(master_key: str) -> None:
    repo = _SpyRepo({"send_mode": "live", "push_staleness_hours": "12"})
    svc = ConfigService(repo, SecretVault(master_key))

    controls = await load_controls(svc)

    assert controls.send_mode == "live"
    assert controls.push_staleness_hours == 12
    assert repo.get_many_calls == 1
    assert repo.get_calls == 0


# --- load_whatsapp_config: bulk reads, no per-key reads ---


async def test_load_whatsapp_config_uses_bulk_reads(master_key: str) -> None:
    vault = SecretVault(master_key)
    data = {
        "whatsapp:access_token": vault.encrypt("tok"),
        "whatsapp:app_secret": vault.encrypt("sec"),
        "whatsapp:verify_token": vault.encrypt("vtok"),
        "whatsapp:phone_number_id": "123",
        "whatsapp:waba_id": "456",
        "whatsapp:api_version": "v23.0",
    }
    repo = _SpyRepo(data)
    svc = ConfigService(repo, vault)

    cfg = await load_whatsapp_config(svc)

    assert cfg == WhatsAppConfig(
        access_token="tok",
        app_secret="sec",
        verify_token="vtok",
        phone_number_id="123",
        waba_id="456",
        api_version="v23.0",
    )
    # One bulk read for the secret group + one for the plain group; never per-key.
    assert repo.get_many_calls == 2
    assert repo.get_calls == 0
