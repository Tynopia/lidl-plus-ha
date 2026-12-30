"""Buttons for Lidl Plus."""

from __future__ import annotations

from typing import override

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import LidlPlusConfigEntry, PromotionsCoordinator
from .entity import LidlPlusEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LidlPlusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the button."""
    async_add_entities(
        [ActivateCouponsButton(entry.runtime_data.promotions, "activate_all_coupons")]
    )


class ActivateCouponsButton(LidlPlusEntity[PromotionsCoordinator], ButtonEntity):
    """Activates all coupons that need no choice."""

    _attr_translation_key = "activate_all_coupons"

    @override
    async def async_press(self) -> None:
        """Activate the coupons."""
        await self.coordinator.async_activate_all()
