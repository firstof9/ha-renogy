"""Binary sensors for Renogy devices."""

import logging
from typing import cast

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from . import RenogyConfigEntry
from .const import BINARY_SENSORS
from .entity import RenogyEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry: RenogyConfigEntry, async_add_devices) -> None:
    """Set up binary_sensor platform."""
    coordinator = entry.runtime_data.coordinator

    binary_sensors = []
    for device_id, device in coordinator.data.items():
        for key, spec in BINARY_SENSORS.items():
            if key in device or key in device["data"]:
                binary_sensors.append(
                    RenogyBinarySensor(
                        spec,
                        device_id,
                        coordinator,
                        entry,
                    )
                )

    async_add_devices(binary_sensors, False)


class RenogyBinarySensor(RenogyEntity, BinarySensorEntity):
    """Implementation of a Renogy binary sensor."""

    entity_description: BinarySensorEntityDescription

    def __init__(
        self,
        sensor_description: BinarySensorEntityDescription,
        device_id: str,
        coordinator: DataUpdateCoordinator,
        config: RenogyConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(sensor_description, device_id, coordinator, config)

    @property
    def is_on(self) -> bool:
        """Return True if the service is on."""
        device = self._device_data
        if device is None:
            return False
        if self._type in device:
            if self._type == "status":
                return device[self._type] == "online"

        data = device.get("data")
        if data is None or self._type not in data:
            _LOGGER.info("binary_sensor [%s] not supported.", self._type)
            return False
        _LOGGER.debug("binary_sensor [%s]: %s", self._name, data[self._type][0])
        return cast(bool, data[self._type][0] == 1)
