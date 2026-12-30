"""Base entity for the Lidl Plus integration."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import LidlPlusCoordinator


class LidlPlusEntity[CoordinatorT: LidlPlusCoordinator[Any]](
    CoordinatorEntity[CoordinatorT]
):
    """An entity of a Lidl Plus account."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: CoordinatorT, key: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        account = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{account}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, account)},
            name=entry.title,
            manufacturer="Lidl",
            model="Lidl Plus",
            entry_type=DeviceEntryType.SERVICE,
        )
