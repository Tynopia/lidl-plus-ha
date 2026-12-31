"""Coordinators for the Lidl Plus integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_COUNTRY
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.storage import Store as JsonStore
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    LidlPlusAuthError,
    LidlPlusBlockedError,
    LidlPlusClient,
    LidlPlusConnectionError,
    LidlPlusError,
    LidlPlusResponseError,
)
from .const import (
    BLOCKED_RETRY_AFTER,
    CONF_SHOPPING_LIST_INTERVAL,
    CONF_STORE,
    COUNTRIES,
    DEFAULT_SHOPPING_LIST_INTERVAL,
    DOMAIN,
    LOGGER,
    PROMOTIONS_INTERVAL,
    PURCHASES_INTERVAL,
)
from .models import (
    Coupon,
    Marketplace,
    Offer,
    PointsSummary,
    Receipt,
    ReceiptDetail,
    ShoppingList,
)
from .statistics import async_import_spending

STORAGE_VERSION = 1
MAX_HISTORY_YEARS = 10
ACTIVATION_PAUSE = 1

# What reading an answer raises when Lidl changed its format.
FORMAT_ERRORS = (AttributeError, IndexError, KeyError, TypeError, ValueError)

type LidlPlusConfigEntry = ConfigEntry[LidlPlusRuntimeData]


@dataclass(slots=True)
class LidlPlusRuntimeData:
    """Runtime data of a config entry."""

    client: LidlPlusClient
    purchases: PurchasesCoordinator
    promotions: PromotionsCoordinator
    shopping_lists: ShoppingListsCoordinator


@dataclass(frozen=True, slots=True)
class PurchasesData:
    """Points and receipts."""

    points: PointsSummary | None
    receipts: list[Receipt]  # oldest first
    last_detail: ReceiptDetail | None

    @property
    def last_receipt(self) -> Receipt | None:
        """Return the newest receipt."""
        return self.receipts[-1] if self.receipts else None

    def since(self, start: datetime) -> list[Receipt]:
        """Return the receipts from a local moment onwards."""
        timezone = dt_util.get_default_time_zone()
        return [r for r in self.receipts if r.local_date(timezone) >= start]


@dataclass(frozen=True, slots=True)
class PromotionsData:
    """Coupons, offers and rewards. A part is None when Lidl did not provide it."""

    loyalty_number: str | None
    user_info: dict[str, Any] | None
    coupons: list[Coupon] | None
    offers: list[Offer] | None
    marketplace: Marketplace | None


class LidlPlusCoordinator[DataT](DataUpdateCoordinator[DataT]):
    """Base coordinator that translates client errors."""

    config_entry: LidlPlusConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: LidlPlusConfigEntry,
        client: LidlPlusClient,
        name: str,
        interval: timedelta,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {name}",
            update_interval=interval,
        )
        self.client = client
        self._failed_parts: set[str] = set()

    async def _async_fetch(self) -> DataT:
        """Fetch the data; client errors are translated by the caller."""
        raise NotImplementedError

    @override
    async def _async_update_data(self) -> DataT:
        try:
            return await self._async_fetch()
        except LidlPlusAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except LidlPlusBlockedError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="blocked",
                retry_after=BLOCKED_RETRY_AFTER,
            ) from err
        except LidlPlusConnectionError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from err
        except (LidlPlusResponseError, *FORMAT_ERRORS) as err:
            LOGGER.debug("Unexpected answer from Lidl", exc_info=True)
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="unexpected_answer"
            ) from err

    async def _async_part[T](self, name: str, request: Awaitable[T]) -> T | None:
        """Return one part, or None when only this part has a problem.

        Not every country has every feature, and Lidl changes its private API now and
        then. That must not take down the rest.
        """
        try:
            result = await request
        except (LidlPlusResponseError, *FORMAT_ERRORS) as err:
            if isinstance(err, LidlPlusBlockedError):
                raise
            if name not in self._failed_parts:
                self._failed_parts.add(name)
                LOGGER.warning(
                    "Lidl gave no usable answer for %s (%s)",
                    name,
                    err if isinstance(err, LidlPlusError) else type(err).__name__,
                )
            return None
        self._failed_parts.discard(name)
        return result


class PurchasesCoordinator(LidlPlusCoordinator[PurchasesData]):
    """Fetches the points balance and the digital receipts."""

    def __init__(
        self, hass: HomeAssistant, entry: LidlPlusConfigEntry, client: LidlPlusClient
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(hass, entry, client, "purchases", PURCHASES_INTERVAL)
        self._store = receipts_store(hass, entry.entry_id)
        self._receipts: dict[str, Receipt] = {}
        self._history_complete = False
        self._detail: ReceiptDetail | None = None

    @override
    async def _async_setup(self) -> None:
        """Load the receipts that are already known."""
        if stored := await self._store.async_load():
            self._receipts = {
                item["id"]: Receipt(**item) for item in stored["receipts"]
            }
            self._history_complete = True

    async def _async_read_receipts(self) -> None:
        """Add new receipts to the known ones."""
        known = dict(self._receipts)
        empty_years = 0
        for year_offset in self._year_offsets():
            receipts = await self.client.async_get_receipts(year_offset)
            # Receipts that were deleted in the app stay: the money was still spent.
            known.update({receipt.id: receipt for receipt in receipts})
            empty_years = 0 if receipts else empty_years + 1
            if empty_years == 2:
                break

        if known != self._receipts or not self._history_complete:
            self._receipts = known
            self._history_complete = True
            await self._store.async_save(
                {"receipts": [asdict(receipt) for receipt in known.values()]}
            )

    async def _async_fetch(self) -> PurchasesData:
        await self._async_part("receipts", self._async_read_receipts())
        receipts = sorted(self._receipts.values(), key=lambda receipt: receipt.date)
        if receipts and (self._detail is None or self._detail.id != receipts[-1].id):
            self._detail = await self._async_part(
                "the last receipt", self.client.async_get_receipt(receipts[-1].id)
            )
        self.client.store_code = self.store_code
        async_import_spending(self.hass, self.config_entry, receipts, self.currency)
        return PurchasesData(
            points=await self._async_part("points", self.client.async_get_points()),
            receipts=receipts,
            last_detail=self._detail,
        )

    def _year_offsets(self) -> range:
        """Return which years to read: all of them once, then only the current one."""
        if not self._history_complete:
            return range(MAX_HISTORY_YEARS)
        # After a start or in January, purchases of last year can be missing as well.
        return range(2 if self.data is None or dt_util.now().month == 1 else 1)

    @property
    def currency(self) -> str:
        """Return the currency of the receipts."""
        if self._detail and self._detail.currency:
            return self._detail.currency
        return COUNTRIES[self.config_entry.data[CONF_COUNTRY]].currency

    @property
    def store_code(self) -> str | None:
        """Return the chosen store, or else the one of the newest receipt."""
        store: str | None = self.config_entry.options.get(CONF_STORE)
        if store:
            return store
        return self._detail.store_id if self._detail else None

    @property
    def required_store_code(self) -> str:
        """Return the store for an action that does not work without one."""
        if not (store := self.store_code):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_store"
            )
        return store


class PromotionsCoordinator(LidlPlusCoordinator[PromotionsData]):
    """Fetches coupons, offers, rewards and the profile."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: LidlPlusConfigEntry,
        client: LidlPlusClient,
        purchases: PurchasesCoordinator,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(hass, entry, client, "promotions", PROMOTIONS_INTERVAL)
        self._purchases = purchases

    async def _async_fetch(self) -> PromotionsData:
        client, store = self.client, self._purchases.store_code
        return PromotionsData(
            loyalty_number=await self._async_part(
                "the card number", client.async_get_loyalty_number()
            ),
            user_info=await self._async_part(
                "the profile", client.async_get_user_info()
            ),
            coupons=await self._async_part("coupons", client.async_get_coupons(store)),
            offers=await self._async_part("offers", client.async_get_offers(store))
            if store
            else None,
            marketplace=await self._async_part(
                "rewards", client.async_get_marketplace(store)
            )
            if store
            else None,
        )

    async def async_set_coupon(self, coupon_id: str, active: bool) -> None:
        """Activate or deactivate one coupon."""
        try:
            await self.client.async_set_coupon(coupon_id, active)
        except LidlPlusError as err:
            raise action_error(err) from err
        finally:
            await self.async_request_refresh()

    async def async_activate_all(self) -> None:
        """Activate all coupons that need no choice, slowly and one at a time."""
        coupons = [c for c in self.data.coupons or [] if c.can_activate]
        try:
            for index, coupon in enumerate(coupons):
                if index:
                    await asyncio.sleep(ACTIVATION_PAUSE)
                await self.client.async_set_coupon(coupon.id, True)
        except LidlPlusError as err:
            raise action_error(err) from err
        finally:
            await self.async_request_refresh()


class ShoppingListsCoordinator(LidlPlusCoordinator[dict[str, ShoppingList]]):
    """Synchronises the shopping lists."""

    def __init__(
        self, hass: HomeAssistant, entry: LidlPlusConfigEntry, client: LidlPlusClient
    ) -> None:
        """Initialize the coordinator."""
        minutes = entry.options.get(
            CONF_SHOPPING_LIST_INTERVAL, DEFAULT_SHOPPING_LIST_INTERVAL
        )
        super().__init__(
            hass, entry, client, "shopping lists", timedelta(minutes=minutes)
        )
        self._write_lock = asyncio.Lock()

    async def _async_fetch(self) -> dict[str, ShoppingList]:
        async with self._write_lock:  # do not overwrite a change with older data
            lists = await self.client.async_get_shopping_lists()
        return {shopping_list.id: shopping_list for shopping_list in lists}

    async def _async_change(
        self, list_id: str, request: Awaitable[list[dict[str, Any]]]
    ) -> None:
        async with self._write_lock:
            try:
                items = await request
            except LidlPlusError as err:
                raise action_error(err) from err
            except FORMAT_ERRORS as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="unexpected_answer"
                ) from err
            changed = ShoppingList(list_id, self.data[list_id].title, items)
            self.async_set_updated_data({**self.data, list_id: changed})

    async def async_add(
        self, list_id: str, title: str, quantity: int, comment: str | None
    ) -> None:
        """Add an item."""
        await self._async_change(
            list_id, self.client.async_add_list_item(list_id, title, quantity, comment)
        )

    async def async_add_product(
        self, list_id: str, product: dict[str, Any], quantity: int
    ) -> None:
        """Add a product from Lidl's catalog."""
        await self._async_change(
            list_id, self.client.async_add_list_product(list_id, product, quantity)
        )

    async def async_update_item(
        self, list_id: str, item_id: str, changes: dict[str, Any]
    ) -> None:
        """Change an item."""
        await self._async_change(
            list_id, self.client.async_update_list_item(list_id, item_id, changes)
        )

    async def async_delete(self, list_id: str, item_ids: list[str]) -> None:
        """Delete items."""
        await self._async_change(
            list_id, self.client.async_delete_list_items(list_id, item_ids)
        )

    async def async_move(
        self, list_id: str, item_id: str, previous_id: str | None
    ) -> None:
        """Move an item."""
        await self._async_change(
            list_id, self.client.async_move_list_item(list_id, item_id, previous_id)
        )


def receipts_store(hass: HomeAssistant, entry_id: str) -> JsonStore[dict[str, Any]]:
    """Return the storage with the receipt totals of an entry."""
    return JsonStore(
        hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.receipts", private=True
    )


def action_error(err: Exception) -> HomeAssistantError:
    """Return the error to show to the user for a failed action."""
    if isinstance(err, LidlPlusConnectionError):
        key = "cannot_connect"
    elif isinstance(err, LidlPlusAuthError):
        key = "auth_failed"
    elif isinstance(err, LidlPlusBlockedError):
        key = "blocked"
    else:
        key = "unexpected_answer"
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)
