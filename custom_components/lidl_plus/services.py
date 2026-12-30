"""Actions of the Lidl Plus integration."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Final

from homeassistant.components.todo import (
    DOMAIN as TODO_DOMAIN,
    TodoListEntityFeature,
)
from homeassistant.const import CommonServiceArgument
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, service
from homeassistant.util import dt as dt_util
import probatio

from .api import MAX_ITEM_QUANTITY, LidlPlusError
from .const import DOMAIN
from .coordinator import FORMAT_ERRORS, LidlPlusConfigEntry, action_error

ATTR_END_DATE: Final = "end_date"
ATTR_PRODUCT_ID: Final = "product_id"
ATTR_QUANTITY: Final = "quantity"
ATTR_QUERY: Final = "query"
ATTR_RECEIPT_ID: Final = "receipt_id"
ATTR_START_DATE: Final = "start_date"

ENTRY_SCHEMA = {probatio.Required(CommonServiceArgument.CONFIG_ENTRY_ID): cv.string}


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions."""
    hass.services.async_register(
        DOMAIN,
        "get_receipts",
        _async_get_receipts,
        probatio.Schema(
            {
                **ENTRY_SCHEMA,
                probatio.Optional(ATTR_START_DATE): cv.date,
                probatio.Optional(ATTR_END_DATE): cv.date,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "get_receipt",
        _async_get_receipt,
        probatio.Schema(
            {**ENTRY_SCHEMA, probatio.Required(ATTR_RECEIPT_ID): cv.string}
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "get_offers",
        _async_get_offers,
        probatio.Schema(ENTRY_SCHEMA),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "search_products",
        _async_search_products,
        probatio.Schema(
            {
                **ENTRY_SCHEMA,
                probatio.Required(ATTR_QUERY): probatio.All(
                    cv.string, probatio.Strip, probatio.Length(min=1)
                ),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        "add_product",
        entity_domain=TODO_DOMAIN,
        # The coupons are a to-do list as well, but nothing can be added there.
        required_features=[TodoListEntityFeature.CREATE_TODO_ITEM],
        schema={
            probatio.Required(ATTR_PRODUCT_ID): cv.string,
            probatio.Optional(ATTR_QUANTITY, default=1): probatio.All(
                probatio.Coerce(int), probatio.Range(min=1, max=MAX_ITEM_QUANTITY)
            ),
        },
        func="async_add_product",
        supports_response=SupportsResponse.OPTIONAL,
    )


def _entry(call: ServiceCall) -> LidlPlusConfigEntry:
    return service.async_get_config_entry(
        call.hass, DOMAIN, call.data[CommonServiceArgument.CONFIG_ENTRY_ID]
    )


async def _async_get_receipts(call: ServiceCall) -> ServiceResponse:
    """Return the receipts in a period, newest first."""
    receipts = _entry(call).runtime_data.purchases.data.receipts
    timezone = dt_util.get_default_time_zone()
    start = call.data.get(ATTR_START_DATE)
    end = call.data.get(ATTR_END_DATE)
    if start and end and end < start:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="end_before_start"
        )
    first = dt_util.start_of_local_day(start) if start else None
    after = dt_util.start_of_local_day(end + timedelta(days=1)) if end else None
    found = [
        (receipt, moment)
        for receipt in reversed(receipts)
        for moment in (receipt.local_date(timezone),)
        if (first is None or moment >= first) and (after is None or moment < after)
    ]
    return {
        "receipts": [
            {**asdict(receipt), "date": moment.isoformat()} for receipt, moment in found
        ],
        "total": round(sum(receipt.total for receipt, _ in found), 2),
    }


async def _async_get_receipt(call: ServiceCall) -> ServiceResponse:
    """Return the articles of one receipt."""
    data = _entry(call).runtime_data
    receipt_id = call.data[ATTR_RECEIPT_ID]
    receipt = next(
        (r for r in data.purchases.data.receipts if r.id == receipt_id), None
    )
    if receipt is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="unknown_receipt"
        )
    try:
        detail = await data.client.async_get_receipt(receipt_id)
    except (LidlPlusError, *FORMAT_ERRORS) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="receipt_failed"
        ) from err
    timezone = dt_util.get_default_time_zone()
    return {
        **asdict(receipt),
        "date": receipt.local_date(timezone).isoformat(),
        "store": detail.store,
        "currency": detail.currency or data.purchases.currency,
        "points": detail.points,
        "items": [asdict(item) for item in detail.items],
        "text": detail.text,
    }


async def _async_get_offers(call: ServiceCall) -> ServiceResponse:
    """Return the weekly offers, including the announced ones."""
    offers = _entry(call).runtime_data.promotions.data.offers or []
    return {
        "offers": [
            {
                **asdict(offer),
                "start": dt_util.as_local(offer.start).isoformat(),
                "end": dt_util.as_local(offer.end).isoformat(),
            }
            for offer in sorted(offers, key=lambda offer: (offer.start, offer.title))
        ]
    }


async def _async_search_products(call: ServiceCall) -> ServiceResponse:
    """Return the products of the store that match a text."""
    data = _entry(call).runtime_data
    store = data.purchases.required_store_code
    try:
        products = await data.client.async_search_products(store, call.data[ATTR_QUERY])
    except (LidlPlusError, *FORMAT_ERRORS) as err:
        raise action_error(err) from err
    return {
        "products": [
            {
                key: dt_util.as_local(value).isoformat()
                if isinstance(value, datetime)
                else value
                for key, value in asdict(product).items()
            }
            for product in products
        ]
    }
