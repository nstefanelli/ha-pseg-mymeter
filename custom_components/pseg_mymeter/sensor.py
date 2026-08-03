"""Diagnostic sensors for the PSE&G statistics pipeline.

These entities carry no energy values -- the energy lives in external
statistics. They exist for two reasons, both load-bearing:

1. **They keep the coordinator polling.** A `DataUpdateCoordinator` with
   no listeners arms its refresh timer exactly once, so it polls at
   startup and then goes quiet forever. HA core hit this in `opower` and
   fixed it with a dummy listener; shipping real entities fixes it
   honestly.
2. **They are the only honest health signal for this data class.**
   Availability lies here: a dead portal session leaves every statistic
   in place and every entity "available" while the data quietly stops
   advancing. The thing to alarm on is the *age* of these timestamps,
   not their availability -- e.g. `last successful sync` older than a day
   or `latest data point` older than three.

The skip reasons (monthly-only gas, empty lag window) ride along as
attributes so the user can tell "not working" from "working, and the
portal has nothing new".
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, PORTAL_HOSTNAME
from .coordinator import PsegData, PsegMyMeterConfigEntry, PsegMyMeterCoordinator

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class PsegSensorDescription(SensorEntityDescription):
    """Describes a PSE&G diagnostic sensor."""

    value_fn: Callable[[PsegData], datetime | None]


SENSORS: tuple[PsegSensorDescription, ...] = (
    PsegSensorDescription(
        key="last_successful_sync",
        translation_key="last_successful_sync",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.last_successful_sync,
    ),
    PsegSensorDescription(
        key="latest_data_point",
        translation_key="latest_data_point",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.latest_data_point,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PsegMyMeterConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the diagnostic sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        PsegMyMeterSensor(coordinator, entry, description) for description in SENSORS
    )


class PsegMyMeterSensor(CoordinatorEntity[PsegMyMeterCoordinator], SensorEntity):
    """A timestamp reporting on the health of the statistics import."""

    _attr_has_entity_name = True
    entity_description: PsegSensorDescription

    def __init__(
        self,
        coordinator: PsegMyMeterCoordinator,
        entry: PsegMyMeterConfigEntry,
        description: PsegSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            entry_type=DeviceEntryType.SERVICE,
            manufacturer="PSE&G",
            name="PSE&G MySmartEnergy",
            configuration_url=f"https://{PORTAL_HOSTNAME}",
        )

    @property
    def native_value(self) -> datetime | None:
        """Return the timestamp this sensor reports."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Expose why an import was skipped, and what the portal offered.

        `status`/`reason` are the whole point: "gas is monthly-only" is a
        legitimate steady state, not a fault, and without a stated reason
        it is indistinguishable from a broken integration.
        """
        data = self.coordinator.data
        if data is None:
            return {}
        attributes: dict[str, object] = {
            "status": data.status,
            "reason": data.reason,
            "data_interval": data.data_interval,
        }
        for service, state in data.services.items():
            attributes[f"{service}_status"] = state.status
            attributes[f"{service}_reason"] = state.reason
            attributes[f"{service}_meter"] = state.meter
            attributes[f"{service}_unit"] = state.unit
            attributes[f"{service}_statistic_ids"] = state.statistic_ids
            attributes[f"{service}_imported_points"] = state.imported
            attributes[f"{service}_series_offered"] = state.series_names
            attributes[f"{service}_series_selected"] = state.selected_series
            # Non-empty for exactly one poll after a resolution change:
            # the ids that were wiped and rewritten.
            attributes[f"{service}_rebuilt_statistic_ids"] = (
                state.rebuilt_statistic_ids
            )
        return attributes
