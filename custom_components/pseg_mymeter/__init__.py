"""The PSE&G MySmartEnergy (MyMeter) integration.

Phase 1 skeleton: the config entry lifecycle exists and imports cleanly,
but nothing is wired up yet. The coordinator, config flow, options flow,
statistics import and the "last successful sync" sensor land in phase 2.

Design decisions already fixed (see the repo README and the homelab plan
`docs/plans/2026-08-03-pseg-mymeter-gas-integration.md`):

- The portal's epoch timestamps are LOCAL WALL TIME stamped as UTC.
  Convert with `dt_util.start_of_local_day()`, never `utc_from_timestamp`
  -- see `pymymeter/VENDORED.md` for the DST proof.
- Data is day-delayed, so readings are injected as external statistics
  (`async_add_external_statistics`), not as live sensors.
- At least one entity must ship: a coordinator with no listeners arms its
  refresh interval only once, so it would poll at startup and then never
  again (HA core hit this exact bug in `opower`).
- Use `async_create_clientsession(hass, cookie_jar=CookieJar(
  quote_cookie=False))` -- a private jar that auto-detaches on unload,
  and `quote_cookie=False` for the portal's ASP.NET cookies.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = []

CONFIG_ENTRY_VERSION = 1


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up PSE&G MySmartEnergy from a config entry."""
    _LOGGER.debug("Setting up %s entry %s (phase 1 skeleton)", DOMAIN, entry.entry_id)
    if PLATFORMS:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if PLATFORMS:
        return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    return True
