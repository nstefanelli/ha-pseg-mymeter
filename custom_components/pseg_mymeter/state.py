"""Persistence for what the stored statistics actually look like.

One fact lives here: the **data resolution the external statistics on
disk were built at**. It has to be persisted, and it has to be persisted
outside the config entry.

Persisted, because a resolution change is only detectable by comparing
the new option against the resolution the recorder's existing rows were
written at, and a config entry reload throws the coordinator (and any
in-memory copy) away.

Outside the config entry, because it is not a setting -- it is an
observation about the recorder's contents. Writing it into `entry.data`
would fire the options update listener on the poll that recorded it,
which is a re-entrancy hazard for no gain.

Keyed per account like `CookieStore`, so a second PSE&G account cannot
make the first one think its statistics were rebuilt.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import STATE_STORAGE_KEY, STATE_STORAGE_VERSION

_DATA_INTERVAL = "data_interval"


class ImportStateStore:
    """Per-account record of how the stored statistics were built."""

    def __init__(self, hass: HomeAssistant, account_key: str) -> None:
        """Initialize the store for one account."""
        self._store: Store[dict[str, Any]] = Store(
            hass, STATE_STORAGE_VERSION, STATE_STORAGE_KEY
        )
        self._account_key = account_key

    async def _async_accounts(self) -> dict[str, Any]:
        data = await self._store.async_load() or {}
        accounts = data.get("accounts") or {}
        return dict(accounts) if isinstance(accounts, dict) else {}

    async def async_load_data_interval(self) -> str | None:
        """Return the resolution the stored statistics were built at.

        `None` means "never recorded", which the caller must treat as the
        0.2.x behaviour (daily) rather than as "no change" -- see
        `LEGACY_DATA_INTERVAL`.
        """
        record = (await self._async_accounts()).get(self._account_key) or {}
        if not isinstance(record, dict):
            return None
        interval = record.get(_DATA_INTERVAL)
        return interval if isinstance(interval, str) else None

    async def async_save_data_interval(self, data_interval: str) -> None:
        """Record the resolution, leaving other accounts alone."""
        accounts = await self._async_accounts()
        record = accounts.get(self._account_key)
        record = dict(record) if isinstance(record, dict) else {}
        record[_DATA_INTERVAL] = data_interval
        accounts[self._account_key] = record
        await self._store.async_save({"accounts": accounts})

    async def async_remove(self) -> None:
        """Drop this account's record (used when an entry is removed)."""
        accounts = await self._async_accounts()
        if accounts.pop(self._account_key, None) is None:
            return
        await self._store.async_save({"accounts": accounts})
