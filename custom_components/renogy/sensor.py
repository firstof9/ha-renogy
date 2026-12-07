"""Renogy sensors."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from . import RenogyConfigEntry
from .const import BLE_SENSOR_TYPES, DOMAIN, SENSOR_TYPES

_LOGGER = logging.getLogger(__name__)

OUTPUT_MODES = {
    0: "Eco",
    1: "Normal",
    2: "Eco",
}
LOAD_OUTPUT_MODES = {
    0: "PV Priority",
    1: "Utility Priority",
    2: "Inverter (Battery) Priority",
}
BATTERY_TYPE = {
    0: "User Defined",
    1: "Flooded",
    2: "Gel",
    3: "AGM",
    4: "Lithium-ion",
    5: "Lithium Iron Phosphate",
}
FILTER_UNITS = ["℃", "KWh", "AH"]
CONNECTION_TYPE = {
    "Bluetooth": "mdi:bluetooth",
    "Zigbee": "mdi:zigbee",
    "RVC": "mdi:cable-data",
    "RS485": "mdi:serial-port",
    "RS232": "mdi:serial-port",
    "Ethernet": "mdi:ethernet-cable",
    "Wifi": "mdi:wifi",
    "CANBUS": "mdi:cable-data",
    "Mesh": "mdi:hubspot",
    "Hub": "mdi:hub",
}


async def async_setup_entry(hass, entry: RenogyConfigEntry, async_add_entities) -> None:
    """Set up the Renogy sensors."""
    coordinator = entry.runtime_data.coordinator
    sensors = []

    all_sensor_types = {**SENSOR_TYPES, **BLE_SENSOR_TYPES}

    for device_id, device in coordinator.data.items():
        for sensor in all_sensor_types:  # pylint: disable=consider-using-dict-items
            if sensor in device.keys():  # pylint: disable=consider-using-dict-items
                sensors.append(
                    RenogySensor(
                        all_sensor_types[sensor], device_id, coordinator, entry
                    )
                )
            elif "data" in device and sensor in device["data"].keys():
                sensors.append(
                    RenogySensor(
                        all_sensor_types[sensor], device_id, coordinator, entry
                    )
                )

    async_add_entities(sensors, False)


class RenogySensor(CoordinatorEntity, SensorEntity):
    """Implementation of a Renogy sensor."""

    def __init__(
        self,
        sensor_description: SensorEntityDescription,
        device_id: str,
        coordinator: DataUpdateCoordinator,
        config: RenogyConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._device_id = device_id
        self._config = config
        self.entity_description = sensor_description
        self._name = sensor_description.name
        self._type = sensor_description.key
        self.unit = sensor_description.native_unit_of_measurement
        self._state = None

        self._attr_icon = sensor_description.icon
        device_data = (
            coordinator.data.get(device_id, {})
            if isinstance(coordinator.data, dict)
            else {}
        )
        device_name = device_data.get("name", device_id)
        self._attr_name = f"{device_name} {self._name}"
        self._attr_unique_id = f"{self._name}_{device_id}"

    @property
    def device_info(self) -> dict:
        """Return a port description for device registry."""
        info = {
            "identifiers": {(DOMAIN, self._device_id)},
        }
        return info

    @property
    def native_value(self) -> Any:
        """Return the state of the sensor."""
        if self._type in self.coordinator.data[self._device_id]:
            raw_top = self.coordinator.data[self._device_id][self._type]
            if self._type == "connection":
                self.update_icon()
            elif self._type == "addTime":
                return (
                    datetime.fromtimestamp(raw_top / 1000, tz=UTC)
                    if isinstance(raw_top, int | float)
                    else None
                )
            return raw_top

        data = self.coordinator.data[self._device_id].get("data")
        if data is None or self._type not in data:
            self._state = None
            return self._state

        val = data[self._type]
        if val is None or not isinstance(val, list | tuple) or len(val) == 0:
            self._state = None
            return self._state

        raw = val[0]
        if self._type == "output":
            value = OUTPUT_MODES.get(raw)
        elif self._type == "loadWattsMode":
            value = LOAD_OUTPUT_MODES.get(raw, raw)
        elif self._type == "batteryType" and isinstance(raw, int):
            value = BATTERY_TYPE.get(raw)
        else:
            value = raw
        self._state = value
        _LOGGER.debug("Sensor [%s] updated value: %s", self._type, self._state)
        return self._state

    @property
    def native_unit_of_measurement(self) -> Any:
        """Return the unit of measurement."""
        data = self.coordinator.data[self._device_id].get("data")
        if not data or self._type not in data:
            return self.unit

        val = data[self._type]
        if not isinstance(val, list | tuple) or len(val) < 2:
            return self.unit

        if val[1] in FILTER_UNITS:
            return self.unit

        if val[1] == "":
            if self.unit is None:
                return None
            return self.unit

        return val[1]

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        data = self.coordinator.data[self._device_id]
        return self._type not in data or (
            self._type in data and data[self._type] is not None
        )

    @property
    def should_poll(self) -> bool:
        """No need to poll. Coordinator notifies entity of updates."""
        return False

    def update_icon(self) -> None:
        """Update connection type icon."""
        connection = self.coordinator.data[self._device_id][self._type]
        self._attr_icon = CONNECTION_TYPE.get(connection, "mdi:help")
