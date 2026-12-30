"""The Lidl Plus integration."""

from __future__ import annotations

from homeassistant.const import CONF_COUNTRY, CONF_LANGUAGE, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import LidlPlusClient
from .const import CONF_DEVICE_ID, CONF_REFRESH_TOKEN, DOMAIN
from .coordinator import (
    LidlPlusConfigEntry,
    LidlPlusRuntimeData,
    PromotionsCoordinator,
    PurchasesCoordinator,
    ShoppingListsCoordinator,
    receipts_store,
)
from .services import async_setup_services

PLATFORMS = [Platform.BUTTON, Platform.SENSOR, Platform.TODO]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the actions."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LidlPlusConfigEntry) -> bool:
    """Set up Lidl Plus from a config entry."""

    @callback
    def save_refresh_token(token: str) -> None:
        """Save the new token at once: Lidl replaces it on every use."""
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_REFRESH_TOKEN: token}
        )

    client = LidlPlusClient(
        async_get_clientsession(hass),
        entry.data[CONF_COUNTRY],
        entry.data[CONF_LANGUAGE],
        entry.data[CONF_DEVICE_ID],
        entry.data[CONF_REFRESH_TOKEN],
        save_refresh_token,
    )
    purchases = PurchasesCoordinator(hass, entry, client)
    await purchases.async_config_entry_first_refresh()
    promotions = PromotionsCoordinator(hass, entry, client, purchases)
    await promotions.async_config_entry_first_refresh()
    # A problem with the shopping lists must not keep the rest from loading.
    shopping_lists = ShoppingListsCoordinator(hass, entry, client)
    await shopping_lists.async_refresh()

    entry.runtime_data = LidlPlusRuntimeData(
        client, purchases, promotions, shopping_lists
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LidlPlusConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: LidlPlusConfigEntry) -> None:
    """Delete the stored receipt totals."""
    await receipts_store(hass, entry.entry_id).async_remove()
