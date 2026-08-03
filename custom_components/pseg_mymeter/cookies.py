"""Cookie-jar persistence for the PSE&G MySmartEnergy session.

Why this file exists at all: PSE&G's Okta org enforces MFA on *every*
login (`rememberDevice=true` plus a persistent `context.deviceToken` did
not suppress the next challenge -- that is org policy). Without persisted
cookies, every Home Assistant restart would cost the user an SMS, and
between the restart and the user noticing, the gas/electric statistics
would simply stop advancing with nothing going unavailable to signal it.

Two deliberate choices:

- **Not** the library's `cookie_file`/`save_cookies()`. Those call
  `aiohttp.CookieJar.save()/load()`, which is blocking file I/O (illegal
  on the event loop) *and* whose on-disk format changed between aiohttp
  3.13 (pickle) and 3.14 (JSON) -- a jar written by one and read by the
  other is unreadable, which on a Home Assistant upgrade would silently
  degrade into "MFA prompt on every restart" again.
- Explicit field-by-field serialization through
  `homeassistant.helpers.storage.Store` (async JSON). Only the fields
  that matter for replaying a cookie are stored, so the format is
  independent of any aiohttp internal.

The old "never persist cookies" rule from the live testing notes came
from *multi-process* jar clobbering (two processes sharing one jar file
killed the portal session in under three minutes). That cannot happen
here: Home Assistant is one process holding one in-memory jar.
"""

from __future__ import annotations

import logging
from http.cookies import CookieError, Morsel
from typing import Any

from aiohttp import CookieJar
from yarl import URL

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import PORTAL_HOSTNAME, STORAGE_KEY, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)

# Serialized keys. Kept explicit so a future aiohttp/http.cookies change
# cannot quietly alter what we persist.
_FIELDS = ("domain", "path", "expires", "secure", "httponly", "samesite")


def serialize_jar(jar: CookieJar) -> list[dict[str, Any]]:
    """Flatten a cookie jar to JSON-safe dicts.

    Session cookies (no `expires`) are included deliberately -- the
    MyMeter ASP.NET session cookies are exactly that, and they are the
    ones worth keeping.
    """
    cookies: list[dict[str, Any]] = []
    for morsel in jar:
        record: dict[str, Any] = {"name": morsel.key, "value": morsel.value}
        for field in _FIELDS:
            value = morsel.get(field) or ""
            if value:
                record[field] = str(value) if not isinstance(value, bool) else value
        cookies.append(record)
    return cookies


def deserialize_into_jar(jar: CookieJar, cookies: list[dict[str, Any]]) -> int:
    """Seed a cookie jar from `serialize_jar()` output; returns the count.

    Each cookie is replayed against its own domain so aiohttp's
    domain-match check accepts it -- the session spans two hosts (the
    MyMeter portal and the Okta org), and replaying everything against
    one response URL would silently drop the other host's cookies.
    """
    restored = 0
    for record in cookies:
        name = record.get("name")
        if not name:
            continue
        domain = record.get("domain") or PORTAL_HOSTNAME
        morsel: Morsel[str] = Morsel()
        value = str(record.get("value", ""))
        try:
            morsel.set(name, value, value)
        except CookieError:
            # Only reachable if the stored file was hand-edited: every
            # cookie in it came out of http.cookies in the first place.
            _LOGGER.debug("Skipping unrestorable cookie %s", name)
            continue
        morsel["domain"] = domain
        morsel["path"] = record.get("path") or "/"
        for field in ("expires", "secure", "httponly", "samesite"):
            if (field_value := record.get(field)) not in (None, "", False):
                morsel[field] = field_value
        jar.update_cookies({name: morsel}, response_url=URL(f"https://{domain}"))
        restored += 1
    return restored


class CookieStore:
    """Per-account cookie persistence backed by `helpers.storage.Store`.

    One `Store` file holds every configured account, keyed by the config
    entry's `unique_id`, so adding a second PSE&G account cannot clobber
    the first one's session.
    """

    def __init__(self, hass: HomeAssistant, account_key: str) -> None:
        """Initialize the store for one account."""
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY, private=True
        )
        self._account_key = account_key

    async def async_load(self) -> list[dict[str, Any]]:
        """Return the stored cookies for this account (empty when none)."""
        data = await self._store.async_load() or {}
        accounts = data.get("accounts") or {}
        cookies = accounts.get(self._account_key) or []
        return cookies if isinstance(cookies, list) else []

    async def async_save(self, cookies: list[dict[str, Any]]) -> None:
        """Persist this account's cookies, leaving other accounts alone."""
        data = await self._store.async_load() or {}
        accounts = dict(data.get("accounts") or {})
        accounts[self._account_key] = cookies
        await self._store.async_save({"accounts": accounts})

    async def async_remove(self) -> None:
        """Drop this account's cookies (used when an entry is removed)."""
        data = await self._store.async_load() or {}
        accounts = dict(data.get("accounts") or {})
        if accounts.pop(self._account_key, None) is None:
            return
        await self._store.async_save({"accounts": accounts})
