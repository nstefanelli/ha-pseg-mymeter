"""Persistence for what the stored statistics actually look like.

Two facts live here, both observations about the recorder's contents
rather than settings:

1. The **data resolution the external statistics on disk were built at**.
   A resolution change is only detectable by comparing the new option
   against the resolution the recorder's existing rows were written at,
   and a config entry reload throws the coordinator (and any in-memory
   copy) away.
2. The **newest data point seen per service**. Without it `self.data` is
   `None` on every fresh coordinator, so every restart and every reload
   re-fetched a full year of hourly reads -- ~8,850 points per series,
   ~18 ms of event-loop time and ~1.3 MB -- to write zero rows.

Both are kept outside the config entry, because writing them into
`entry.data` would fire the options update listener on the poll that
recorded them, which is a re-entrancy hazard for no gain.

Keyed per account like `CookieStore`, so a second PSE&G account cannot
make the first one think its statistics were rebuilt.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import STATE_STORAGE_KEY, STATE_STORAGE_VERSION

_DATA_INTERVAL = "data_interval"
_LATEST_POINTS = "latest_points"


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

    async def _async_record(self) -> dict[str, Any]:
        record = (await self._async_accounts()).get(self._account_key)
        return dict(record) if isinstance(record, dict) else {}

    async def _async_write(self, record: dict[str, Any]) -> None:
        accounts = await self._async_accounts()
        accounts[self._account_key] = record
        await self._store.async_save({"accounts": accounts})

    async def async_save_data_interval(self, data_interval: str) -> None:
        """Record the resolution, leaving other accounts alone."""
        record = await self._async_record()
        record[_DATA_INTERVAL] = data_interval
        await self._async_write(record)

    async def async_load_latest_points(self) -> dict[str, datetime]:
        """Return the newest data point seen per service.

        Unparseable or non-string entries are dropped rather than
        raising: this is a cache, and the only cost of a miss is one
        full-window fetch.
        """
        stored = (await self._async_record()).get(_LATEST_POINTS)
        if not isinstance(stored, dict):
            return {}
        points: dict[str, datetime] = {}
        for service, raw in stored.items():
            if not isinstance(raw, str):
                continue
            if (parsed := dt_util.parse_datetime(raw)) is not None:
                points[service] = parsed
        return points

    async def async_save_latest_points(self, points: dict[str, datetime]) -> None:
        """Record the newest data point per service."""
        record = await self._async_record()
        record[_LATEST_POINTS] = {
            service: point.isoformat() for service, point in points.items()
        }
        await self._async_write(record)

    async def async_remove(self) -> None:
        """Drop this account's record (used when an entry is removed)."""
        accounts = await self._async_accounts()
        if accounts.pop(self._account_key, None) is None:
            return
        await self._store.async_save({"accounts": accounts})
