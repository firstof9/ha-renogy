"""Base entity for Renogy integration."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from . import RenogyConfigEntry
from .const import DOMAIN


class RenogyEntity(CoordinatorEntity):
    """Base entity for Renogy devices."""

    def __init__(
        self,
        entity_description: EntityDescription,
        device_id: str,
        coordinator: DataUpdateCoordinator,
        config: RenogyConfigEntry,
    ) -> None:
        """Initialize the Renogy entity."""
        super().__init__(coordinator)
        self._device_id = device_id
        self._config = config
        self.entity_description = entity_description
        self._name = entity_description.name
        self._type = entity_description.key

        device_data = self._device_data or {}
        device_name = device_data.get("name", device_id)
        self._attr_name = f"{device_name} {self._name}"
        self._attr_unique_id = f"{self._name}_{device_id}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})

    @property
    def _device_data(self) -> dict[str, Any] | None:
        """Return the coordinator data dictionary for this device."""
        if not isinstance(self.coordinator.data, dict):
            return None
        return self.coordinator.data.get(self._device_id)
