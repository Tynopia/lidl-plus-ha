"""Diagnostics for Lidl Plus: only settings and counts, no personal data."""

from __future__ import annotations

from typing import Any

from homeassistant.const import CONF_COUNTRY, CONF_LANGUAGE
from homeassistant.core import HomeAssistant

from .const import CONF_SHOPPING_LIST_INTERVAL, CONF_STORE
from .coordinator import LidlPlusConfigEntry


def _count(items: list[Any] | None) -> int | None:
    return None if items is None else len(items)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: LidlPlusConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    data = entry.runtime_data
    purchases, promotions = data.purchases.data, data.promotions.data
    lists = data.shopping_lists.data or {}
    return {
        "country": entry.data[CONF_COUNTRY],
        "language": entry.data[CONF_LANGUAGE],
        "store_chosen": bool(entry.options.get(CONF_STORE)),
        "shopping_list_interval": entry.options.get(CONF_SHOPPING_LIST_INTERVAL),
        "last_update_success": {
            "purchases": data.purchases.last_update_success,
            "promotions": data.promotions.last_update_success,
            "shopping_lists": data.shopping_lists.last_update_success,
        },
        "points": purchases.points is not None,
        "receipts": len(purchases.receipts),
        "last_receipt_items": _count(
            purchases.last_detail.items if purchases.last_detail else None
        ),
        "coupons": _count(promotions.coupons),
        "offers": _count(promotions.offers),
        "rewards": _count(
            promotions.marketplace.rewards if promotions.marketplace else None
        ),
        # Names of fields only: they show whether Lidl changed the format.
        "shopping_lists": [
            {
                "items": len(shopping_list.items),
                "fields": sorted({key for item in shopping_list.items for key in item}),
            }
            for shopping_list in lists.values()
        ],
    }
