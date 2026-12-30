"""To-do lists for Lidl Plus: the shopping lists of the app and the coupons."""

from __future__ import annotations

import re
from typing import Any, override

from homeassistant.components.todo import (
    TodoItem,
    TodoItemStatus,
    TodoListEntity,
    TodoListEntityFeature,
)
from homeassistant.core import HomeAssistant, ServiceResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import LidlPlusError
from .const import DOMAIN
from .coordinator import (
    FORMAT_ERRORS,
    LidlPlusConfigEntry,
    PromotionsCoordinator,
    ShoppingListsCoordinator,
    action_error,
)
from .entity import LidlPlusEntity

PARALLEL_UPDATES = 1

# A to-do item has no quantity, so "2 x Milk" is used in both directions.
# The app allows up to 99.
_QUANTITY = re.compile(r"^(\d{1,2})\s*[x×]\s+(\S.*)$", re.IGNORECASE | re.DOTALL)


def split_quantity(summary: str) -> tuple[int, str]:
    """Split '2 x Milk' into quantity and title."""
    if (match := _QUANTITY.match(summary.strip())) and int(match[1]) > 0:
        return int(match[1]), match[2]
    return 1, summary.strip()


def _summary(item: dict[str, Any]) -> str:
    title, quantity = item.get("title") or "", item.get("quantity") or 1
    return title if quantity == 1 else f"{quantity:g} x {title}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LidlPlusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the to-do lists."""
    coordinator = entry.runtime_data.shopping_lists
    async_add_entities([CouponList(entry.runtime_data.promotions, "coupons")])
    known: set[str] = set()

    @callback
    def add_new_lists() -> None:
        """Add an entity for every list that appeared in the app."""
        current = set(coordinator.data or {})
        new = current - known
        known.intersection_update(current)  # a list can come back
        known.update(new)
        async_add_entities(LidlShoppingList(coordinator, list_id) for list_id in new)

    add_new_lists()
    entry.async_on_unload(coordinator.async_add_listener(add_new_lists))


class LidlShoppingList(LidlPlusEntity[ShoppingListsCoordinator], TodoListEntity):
    """A shopping list, synchronised with the app."""

    _attr_translation_key = "shopping_list"
    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM
        | TodoListEntityFeature.UPDATE_TODO_ITEM
        | TodoListEntityFeature.DELETE_TODO_ITEM
        | TodoListEntityFeature.MOVE_TODO_ITEM
        | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
    )

    def __init__(self, coordinator: ShoppingListsCoordinator, list_id: str) -> None:
        """Initialize the list."""
        super().__init__(coordinator, f"shopping_list_{list_id}")
        self._list_id = list_id
        if title := coordinator.data[list_id].title:
            self._attr_name = title

    @property
    @override
    def available(self) -> bool:
        """Return whether the list still exists."""
        return super().available and self._list_id in self.coordinator.data

    @property
    @override
    def todo_items(self) -> list[TodoItem] | None:
        """Return the items."""
        if not (shopping_list := self.coordinator.data.get(self._list_id)):
            return None
        return [
            TodoItem(
                uid=item["id"],
                summary=_summary(item),
                status=TodoItemStatus.COMPLETED
                if item.get("isChecked")
                else TodoItemStatus.NEEDS_ACTION,
                description=item.get("comment") or None,
            )
            for item in shopping_list.items
        ]

    @override
    async def async_create_todo_item(self, item: TodoItem) -> None:
        """Add an item."""
        quantity, title = split_quantity(item.summary or "")
        await self.coordinator.async_add(
            self._list_id, title, quantity, item.description
        )

    @override
    async def async_update_todo_item(self, item: TodoItem) -> None:
        """Change an item, sending only what really changed."""
        if not item.uid:
            return
        old = next((i for i in self.todo_items or [] if i.uid == item.uid), None)
        changes: dict[str, Any] = {}
        if old is None or item.status != old.status:
            changes["isChecked"] = item.status == TodoItemStatus.COMPLETED
        if item.summary and (old is None or item.summary != old.summary):
            changes["quantity"], changes["title"] = split_quantity(item.summary)
        if old is None or item.description != old.description:
            changes["comment"] = item.description
        if changes:
            await self.coordinator.async_update_item(self._list_id, item.uid, changes)

    async def async_add_product(
        self, product_id: str, quantity: int
    ) -> ServiceResponse:
        """Add a product from Lidl's catalog (action add_product)."""
        store = self.coordinator.config_entry.runtime_data.purchases.required_store_code
        try:
            product = await self.coordinator.client.async_get_product(store, product_id)
        except (LidlPlusError, *FORMAT_ERRORS) as err:
            raise action_error(err) from err
        if product is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="unknown_product"
            )
        await self.coordinator.async_add_product(self._list_id, product, quantity)
        return {"title": product["title"], "brand": product.get("brand")}

    @override
    async def async_delete_todo_items(self, uids: list[str]) -> None:
        """Delete items."""
        await self.coordinator.async_delete(self._list_id, uids)

    @override
    async def async_move_todo_item(
        self, uid: str, previous_uid: str | None = None
    ) -> None:
        """Move an item."""
        await self.coordinator.async_move(self._list_id, uid, previous_uid)


class CouponList(LidlPlusEntity[PromotionsCoordinator], TodoListEntity):
    """The coupons: a ticked coupon is activated."""

    _attr_translation_key = "coupons"
    _attr_supported_features = TodoListEntityFeature.UPDATE_TODO_ITEM

    @property
    @override
    def todo_items(self) -> list[TodoItem] | None:
        """Return the coupons that are active or can be activated."""
        if (coupons := self.coordinator.data.coupons) is None:
            return None
        return [
            TodoItem(
                uid=coupon.id,
                summary=coupon.label,
                status=TodoItemStatus.COMPLETED
                if coupon.active
                else TodoItemStatus.NEEDS_ACTION,
                due=coupon.end,
                description=coupon.description,
            )
            for coupon in coupons
            if coupon.active or coupon.can_activate
        ]

    @override
    async def async_update_todo_item(self, item: TodoItem) -> None:
        """Activate or deactivate a coupon."""
        coupons = self.coordinator.data.coupons or []
        coupon = next((c for c in coupons if c.id == item.uid), None)
        active = item.status == TodoItemStatus.COMPLETED
        if coupon is None or coupon.active == active:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="coupon_read_only"
            )
        await self.coordinator.async_set_coupon(coupon.id, active)
