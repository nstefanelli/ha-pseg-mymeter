"""The PSE&G MySmartEnergy (MyMeter) integration.

Design decisions that the rest of the code depends on (see the repo
README and the homelab plan
`docs/plans/2026-08-03-pseg-mymeter-gas-integration.md`):

- The portal's epoch timestamps are LOCAL WALL TIME stamped as UTC. They
  are reinterpreted in `statistics_import.portal_time_to_utc()`, never
  with `dt_util.utc_from_timestamp` -- see `pymymeter/VENDORED.md` for
  the DST proof.
- Data is day-delayed, so readings are injected as external statistics
  (`async_add_external_statistics`), not as live sensors.
- At least one entity must ship: a coordinator with no listeners arms its
  refresh interval only once, so it would poll at startup and then never
  again (HA core hit this exact bug in `opower`). `sensor.py` provides
  them, and the coordinator registers its own no-op listener as a belt to
  that braces.
- Session cookies are persisted with `helpers.storage.Store`, because
  this Okta org sends an SMS on every login and a restart would
  otherwise cost the user one -- silently, since stale statistics do not
  make anything unavailable.
- A change to the poll interval is applied in place. Reloading the entry
  for it would be a needless session teardown, and the session is the
  expensive thing here.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import (
    CONF_DATA_INTERVAL,
    CONF_IMPORT_COST,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SERVICES,
    DEFAULT_IMPORT_COST,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DEFAULT_SERVICES,
)
from .cookies import CookieStore
from .coordinator import (
    PsegMyMeterConfigEntry,
    PsegMyMeterCoordinator,
    resolve_data_interval,
)
from .state import ImportStateStore

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]

CONFIG_ENTRY_VERSION = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: PsegMyMeterConfigEntry
) -> bool:
    """Set up PSE&G MySmartEnergy from a config entry."""
    coordinator = PsegMyMeterCoordinator(hass, entry)
    await coordinator.async_load_cookies()
    # Before the first refresh, not after: the first poll is the one that
    # has to clear and rewrite the statistics if the resolution changed.
    await coordinator.async_load_import_state()
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: PsegMyMeterConfigEntry
) -> bool:
    """Unload a config entry, keeping the session for next time."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
    return unloaded


async def async_remove_entry(
    hass: HomeAssistant, entry: PsegMyMeterConfigEntry
) -> None:
    """Drop the stored cookies and import state when the account goes."""
    account_key = entry.unique_id or entry.entry_id
    await CookieStore(hass, account_key).async_remove()
    await ImportStateStore(hass, account_key).async_remove()


async def async_update_listener(
    hass: HomeAssistant, entry: PsegMyMeterConfigEntry
) -> None:
    """Apply an options change with the smallest blast radius that works.

    Changing which services or whether costs are imported changes the set
    of statistics and entities, so the entry has to be reloaded. So does
    changing the data resolution: it changes what is requested from the
    portal *and* obsoletes every stored point, and the rebuild is armed
    at setup so that it runs before the first poll of the new
    coordinator. Changing only the poll interval does not: the
    coordinator's `update_interval` setter reschedules in place, which
    keeps the authenticated session alive and therefore does not risk an
    MFA prompt.
    """
    coordinator = entry.runtime_data
    services = list(entry.options.get(CONF_SERVICES, DEFAULT_SERVICES))
    import_cost = bool(entry.options.get(CONF_IMPORT_COST, DEFAULT_IMPORT_COST))
    data_interval = resolve_data_interval(entry.options.get(CONF_DATA_INTERVAL))

    if (
        services != coordinator.services
        or import_cost != coordinator.import_cost
        or data_interval != coordinator.data_interval
    ):
        _LOGGER.debug(
            "Services, cost import or data resolution changed; reloading %s",
            entry.entry_id,
        )
        await hass.config_entries.async_reload(entry.entry_id)
        return

    hours = float(
        entry.options.get(CONF_SCAN_INTERVAL_HOURS, DEFAULT_SCAN_INTERVAL_HOURS)
    )
    if coordinator.update_interval != timedelta(hours=hours):
        coordinator.async_set_scan_interval(hours)
