"""Sensors for Lidl Plus: points, spending, receipts, coupons and offers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util

from .coordinator import (
    LidlPlusConfigEntry,
    PromotionsCoordinator,
    PromotionsData,
    PurchasesCoordinator,
    PurchasesData,
)
from .entity import LidlPlusEntity

PARALLEL_UPDATES = 0


def _start_of_day() -> datetime:
    return dt_util.start_of_local_day()


def _start_of_month() -> datetime:
    return dt_util.start_of_local_day(dt_util.now().date().replace(day=1))


def _start_of_year() -> datetime:
    return dt_util.start_of_local_day(dt_util.now().date().replace(month=1, day=1))


@dataclass(frozen=True, kw_only=True)
class PurchasesSensorDescription(SensorEntityDescription):
    """Describes a sensor about points or receipts."""

    value_fn: Callable[[PurchasesData], StateType | datetime]
    attributes_fn: Callable[[PurchasesData], dict[str, Any] | None] | None = None
    monetary: bool = False


@dataclass(frozen=True, kw_only=True)
class SpendingSensorDescription(SensorEntityDescription):
    """Describes a sensor with the spending in a calendar period."""

    period_start: Callable[[], datetime]


@dataclass(frozen=True, kw_only=True)
class PromotionsSensorDescription(SensorEntityDescription):
    """Describes a sensor about coupons, offers, rewards or the profile."""

    value_fn: Callable[[PromotionsData], StateType | datetime]
    attributes_fn: Callable[[PromotionsData], dict[str, Any] | None] | None = None


def _last_receipt_attributes(data: PurchasesData) -> dict[str, Any] | None:
    if not (receipt := data.last_receipt):
        return None
    attributes: dict[str, Any] = {
        "receipt_id": receipt.id,
        "articles": receipt.articles,
        "coupons_used": receipt.coupons_used,
    }
    if (detail := data.last_detail) and detail.id == receipt.id:
        attributes |= {
            "store": detail.store,
            "points": detail.points,
            "items": [asdict(item) for item in detail.items],
        }
    return attributes


def _last_receipt_date(data: PurchasesData) -> datetime | None:
    if not (receipt := data.last_receipt):
        return None
    return receipt.local_date(dt_util.get_default_time_zone())


PURCHASES_SENSORS = (
    PurchasesSensorDescription(
        key="points",
        translation_key="points",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.points.total if data.points else None,
    ),
    PurchasesSensorDescription(
        key="upcoming_points",
        translation_key="upcoming_points",
        entity_registry_enabled_default=False,
        value_fn=lambda data: data.points.upcoming if data.points else None,
    ),
    PurchasesSensorDescription(
        key="last_receipt",
        translation_key="last_receipt",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        monetary=True,
        value_fn=lambda data: data.last_receipt.total if data.last_receipt else None,
        attributes_fn=_last_receipt_attributes,
    ),
    PurchasesSensorDescription(
        key="last_receipt_saved",
        translation_key="last_receipt_saved",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        monetary=True,
        value_fn=lambda data: data.last_receipt.saved if data.last_receipt else None,
    ),
    PurchasesSensorDescription(
        key="last_purchase",
        translation_key="last_purchase",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_last_receipt_date,
    ),
    PurchasesSensorDescription(
        key="purchases_this_month",
        translation_key="purchases_this_month",
        value_fn=lambda data: len(data.since(_start_of_month())),
    ),
)

SPENDING_SENSORS = (
    SpendingSensorDescription(
        key="spending_today",
        translation_key="spending_today",
        period_start=_start_of_day,
    ),
    SpendingSensorDescription(
        key="spending_this_month",
        translation_key="spending_this_month",
        period_start=_start_of_month,
    ),
    SpendingSensorDescription(
        key="spending_this_year",
        translation_key="spending_this_year",
        period_start=_start_of_year,
    ),
)


def _active_offers(data: PromotionsData) -> int | None:
    if data.offers is None:
        return None
    now = dt_util.utcnow()
    return sum(offer.start <= now <= offer.end for offer in data.offers)


def _redeemable_rewards(data: PromotionsData) -> dict[str, Any] | None:
    if data.marketplace is None:
        return None
    rewards = sorted(data.marketplace.rewards, key=lambda r: (r.points, r.name))
    return {
        "rewards": [
            {"name": reward.name, "points": reward.points}
            for reward in rewards
            if reward.redeemable
        ]
    }


PROMOTIONS_SENSORS = (
    PromotionsSensorDescription(
        key="available_coupons",
        translation_key="available_coupons",
        value_fn=lambda data: (
            None if data.coupons is None else sum(c.can_activate for c in data.coupons)
        ),
    ),
    PromotionsSensorDescription(
        key="active_coupons",
        translation_key="active_coupons",
        value_fn=lambda data: (
            None if data.coupons is None else sum(c.active for c in data.coupons)
        ),
    ),
    PromotionsSensorDescription(
        key="offers",
        translation_key="offers",
        value_fn=_active_offers,
    ),
    PromotionsSensorDescription(
        key="redeemable_rewards",
        translation_key="redeemable_rewards",
        value_fn=lambda data: (
            None
            if data.marketplace is None
            else sum(reward.redeemable for reward in data.marketplace.rewards)
        ),
        attributes_fn=_redeemable_rewards,
    ),
    PromotionsSensorDescription(
        key="expiring_points",
        translation_key="expiring_points",
        value_fn=lambda data: (
            data.marketplace.points_to_expire if data.marketplace else None
        ),
    ),
    PromotionsSensorDescription(
        key="points_expiration",
        translation_key="points_expiration",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: (
            data.marketplace.next_expiration if data.marketplace else None
        ),
    ),
    PromotionsSensorDescription(
        key="card_number",
        translation_key="card_number",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda data: data.loyalty_number,
    ),
    PromotionsSensorDescription(
        key="account_name",
        translation_key="account_name",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda data: _account_name(data.user_info),
    ),
)


def _account_name(user_info: dict[str, Any] | None) -> str | None:
    if not user_info:
        return None
    names = (user_info.get("given_name"), user_info.get("family_name"))
    return " ".join(str(n) for n in names if n) or user_info.get("name")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LidlPlusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    data = entry.runtime_data
    async_add_entities(
        [
            *(PurchasesSensor(data.purchases, d) for d in PURCHASES_SENSORS),
            *(SpendingSensor(data.purchases, d) for d in SPENDING_SENSORS),
            *(PromotionsSensor(data.promotions, d) for d in PROMOTIONS_SENSORS),
        ]
    )

    @callback
    def new_day(now: datetime) -> None:
        """Start the new day, month or year without waiting for the next request."""
        data.purchases.async_update_listeners()

    entry.async_on_unload(async_track_time_change(hass, new_day, 0, 0, 0))


class PurchasesSensor(LidlPlusEntity[PurchasesCoordinator], SensorEntity):
    """A sensor about points or receipts."""

    entity_description: PurchasesSensorDescription
    _unrecorded_attributes = frozenset({"items"})

    def __init__(
        self, coordinator: PurchasesCoordinator, description: PurchasesSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        if description.monetary:
            self._attr_native_unit_of_measurement = coordinator.currency

    @property
    @override
    def native_value(self) -> StateType | datetime:
        """Return the value."""
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the details."""
        if attributes_fn := self.entity_description.attributes_fn:
            return attributes_fn(self.coordinator.data)
        return None


class SpendingSensor(LidlPlusEntity[PurchasesCoordinator], SensorEntity):
    """The spending in the current day, month or year."""

    entity_description: SpendingSensorDescription
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 2

    def __init__(
        self, coordinator: PurchasesCoordinator, description: SpendingSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._attr_native_unit_of_measurement = coordinator.currency

    @property
    @override
    def last_reset(self) -> datetime:
        """Return the start of the period."""
        return self.entity_description.period_start()

    @property
    @override
    def native_value(self) -> float:
        """Return the sum of the receipts in the period."""
        receipts = self.coordinator.data.since(self.entity_description.period_start())
        return round(sum(receipt.total for receipt in receipts), 2)


class PromotionsSensor(LidlPlusEntity[PromotionsCoordinator], SensorEntity):
    """A sensor about coupons, offers, rewards or the profile."""

    entity_description: PromotionsSensorDescription
    _unrecorded_attributes = frozenset({"rewards"})

    def __init__(
        self,
        coordinator: PromotionsCoordinator,
        description: PromotionsSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    @override
    def native_value(self) -> StateType | datetime:
        """Return the value."""
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the details."""
        if attributes_fn := self.entity_description.attributes_fn:
            return attributes_fn(self.coordinator.data)
        return None
