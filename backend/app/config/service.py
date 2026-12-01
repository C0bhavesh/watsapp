from collections.abc import Sequence

from app.config.crypto import SecretVault
from app.store.base import ConfigRepo


class ConfigService:
    def __init__(self, repo: ConfigRepo, vault: SecretVault) -> None:
        self._repo = repo
        self._vault = vault

    async def get_plain(self, key: str) -> str | None:
        return await self._repo.get(key)

    async def get_many_plain(self, keys: Sequence[str]) -> dict[str, str]:
        """Bulk plain read -- one repo round trip. Absent keys omitted (as get_plain -> None)."""
        return await self._repo.get_many(keys)

    async def get_many_secret(self, keys: Sequence[str]) -> dict[str, str]:
        """Bulk secret read -- one repo round trip, each present value decrypted. Absent keys are
        omitted (as get_secret -> None); a value that fails to decrypt raises VaultError, exactly
        as get_secret does per key."""
        raw = await self._repo.get_many(keys)
        return {key: self._vault.decrypt(value) for key, value in raw.items()}

    async def set_plain(self, key: str, value: str) -> None:
        await self._repo.set(key, value)

    async def get_secret(self, key: str) -> str | None:
        raw = await self._repo.get(key)
        return None if raw is None else self._vault.decrypt(raw)

    async def set_secret(self, key: str, value: str) -> None:
        await self._repo.set(key, self._vault.encrypt(value))
