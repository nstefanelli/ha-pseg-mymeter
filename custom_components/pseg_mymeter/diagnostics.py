"""Diagnostics for PSE&G MySmartEnergy.

Everything that could re-enter the account is redacted. That is not
box-ticking: a MyMeter session cookie is a *bearer* credential for a
logged-in utility account, so a diagnostics download pasted into a
GitHub issue would hand over the account without needing the password or
the MFA code.

For the same reason nothing in this integration ever logs a SAML
response or a `Set-Cookie` header -- a SAML assertion is a replayable
credential too, and it is large enough that it tends to get pasted
wholesale.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_COOKIES, CONF_PASSWORD, CONF_USERNAME
from .coordinator import PsegMyMeterConfigEntry

TO_REDACT = {
    CONF_PASSWORD,
    CONF_COOKIES,
    CONF_USERNAME,
    "cookies",
    "password",
    "sessionToken",
    "session_token",
    "stateToken",
    "state_token",
    "SAMLResponse",
    "RelayState",
    "unique_id",
    "title",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PsegMyMeterConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data

    services: dict[str, Any] = {}
    if data is not None:
        for service, state in data.services.items():
            services[service] = {
                "status": state.status,
                "reason": state.reason,
                # The meter number is what makes a statistic id stable,
                # so it is the one identifier worth keeping: it is
                # already visible in every statistic id in the recorder.
                "meter": state.meter,
                "unit": state.unit,
                "series_offered": state.series_names,
                "series_selected": state.selected_series,
                "statistic_ids": state.statistic_ids,
                "imported_points": state.imported,
                "latest_data_point": state.latest_data_point,
            }

    return {
        "entry": async_redact_data(
            {
                "data": dict(entry.data),
                "options": dict(entry.options),
                "unique_id": entry.unique_id,
                "version": entry.version,
                "source": entry.source,
            },
            TO_REDACT,
        ),
        "coordinator": {
            "update_interval": str(coordinator.update_interval),
            "services": coordinator.services,
            "import_cost": coordinator.import_cost,
            "last_update_success": coordinator.last_update_success,
            "last_successful_sync": data.last_successful_sync if data else None,
            "latest_data_point": data.latest_data_point if data else None,
            # The same three signals the diagnostic entities carry, so a
            # download stands on its own: `last_update_success` above is
            # about the coordinator, these are about the pipeline.
            "status": data.status if data else None,
            "reason": data.reason if data else None,
            "data_interval": coordinator.data_interval,
        },
        "services": services,
    }
