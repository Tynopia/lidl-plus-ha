"""Data models for Lidl Plus, independent of Home Assistant.

Lidl does not document its API. The fields are those that the Android app 17.14.25
reads. The constructors insist on the fields that are needed and ignore the rest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from html.parser import HTMLParser
import re
from typing import Any, Self


def to_number(value: Any) -> float:
    """Convert a number or a printed amount such as '1.234,56' to a float."""
    if isinstance(value, int | float):
        return float(value)
    text = str(value).strip()
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    return float(text)


def to_moment(value: str) -> datetime:
    """Parse a timestamp; without an offset it is UTC."""
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Receipt:
    """One entry of the digital receipt list."""

    id: str
    date: str
    total: float
    saved: float | None
    articles: int | None
    coupons_used: int | None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Self:
        """Create a receipt from an entry of the receipt list."""
        datetime.fromisoformat(data["date"])  # refuse a new format right here
        savings = data.get("savings")
        return cls(
            id=str(data["id"]),
            date=data["date"],
            total=float(data["totalAmount"]),
            saved=None if savings is None else float(savings),
            articles=data.get("articlesCount"),
            coupons_used=data.get("couponsUsedCount"),
        )

    def local_date(self, timezone: tzinfo) -> datetime:
        """Return the time of purchase.

        The app shows the time as it is written, without converting it from the given
        offset, so it is the local time in the store.
        """
        return datetime.fromisoformat(self.date).replace(tzinfo=timezone)


@dataclass(frozen=True, slots=True)
class ReceiptItem:
    """One article on a receipt."""

    name: str
    quantity: float
    price: float
    discount: float = 0.0
    article_id: str | None = None


@dataclass(frozen=True, slots=True)
class ReceiptDetail:
    """The contents of one receipt, without payment details."""

    id: str
    store_id: str | None
    store: str | None
    currency: str | None
    points: int | None
    items: list[ReceiptItem]
    text: str | None

    @classmethod
    def from_api(cls, receipt_id: str, data: dict[str, Any]) -> Self:
        """Create receipt details.

        Lidl sends either separate articles or a printed receipt as HTML. The app only
        displays that HTML, so it is passed on as plain text and not interpreted.
        """
        store = data.get("store") or {}
        points = data.get("collectingModel") or {}
        html = data.get("htmlPrintedReceipt")
        return cls(
            id=receipt_id,
            store_id=store.get("id") or data.get("storeID"),
            store=store.get("name"),
            currency=(data.get("currency") or {}).get("code"),
            points=points.get("points") if points.get("arePointsAvailable") else None,
            items=[
                *_line_items(data.get("itemsLine") or []),
                *_order_items(data.get("items") or []),
            ],
            text=html_to_text(html) if html else None,
        )


def _line_items(lines: list[dict[str, Any]]) -> list[ReceiptItem]:
    """Return the articles of a purchase in a store."""
    items = []
    for line in lines:
        discounts = [to_number(d["amount"]) for d in line.get("discounts") or []]
        items.append(
            ReceiptItem(
                name=line["name"],
                quantity=to_number(line["quantity"]),
                price=to_number(line["originalAmount"]),
                discount=round(sum(abs(amount) for amount in discounts), 2),
                article_id=line.get("codeInput"),
            )
        )
        if deposit := line.get("deposit"):
            items.append(
                ReceiptItem(
                    name=deposit["description"],
                    quantity=to_number(deposit.get("quantity") or 1),
                    price=to_number(deposit["amount"]),
                )
            )
    return items


def _order_items(lines: list[dict[str, Any]]) -> list[ReceiptItem]:
    """Return the articles of a purchase that did not come from a store till."""
    return [
        ReceiptItem(
            name=line["description"],
            quantity=float(line["quantity"]),
            price=float(line["grossAmount"]),
        )
        for line in lines
    ]


_HIDDEN_TAGS = frozenset({"head", "script", "style", "title"})
_LINE_TAGS = frozenset(
    {"br", "div", "h1", "h2", "h3", "h4", "hr", "li", "p", "pre", "table", "tr"}
)


class _TextOnly(HTMLParser):
    """Collect the visible text of a page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif tag in _LINE_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif tag in _LINE_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    """Return the text of an HTML page, line by line."""
    parser = _TextOnly()
    parser.feed(html)
    parser.close()
    lines = [line.rstrip() for line in "".join(parser.parts).splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n")


@dataclass(frozen=True, slots=True)
class PointsSummary:
    """The points balance."""

    total: int
    upcoming: int

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Self:
        """Create a balance from the summary endpoint."""
        return cls(total=int(data["total"]), upcoming=int(data["upcoming"]))


@dataclass(frozen=True, slots=True)
class Reward:
    """A coupon that can be bought with points."""

    id: str
    name: str
    points: int
    redeemable: bool

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Self:
        """Create a reward from a marketplace item."""
        return cls(
            id=str(data["id"]),
            name=data["summary"],
            points=int(data["points"]),
            redeemable=str(data["state"]).lower() == "available"
            and data["exchangeButtonIsEnabled"] is True
            and not data.get("isDisabled")
            and not data.get("isBlocked"),
        )


@dataclass(frozen=True, slots=True)
class Marketplace:
    """The rewards shop."""

    rewards: list[Reward]
    points_to_expire: int
    next_expiration: datetime | None


# Sections of the coupon list with coupons for the user's own stores. The others are
# for other stores, self-scanning, vending machines, charging and the online shop.
_OWN_STORE_SECTIONS = frozenset({"AllStores", "FavoriteStore", "StoreAndOnline"})


@dataclass(frozen=True, slots=True)
class Coupon:
    """A Lidl Plus coupon."""

    id: str
    title: str
    discount: str | None
    description: str | None
    end: datetime
    active: bool
    can_activate: bool

    @property
    def label(self) -> str:
        """Return a short name such as '-20% Bananas'."""
        return " ".join(part for part in (self.discount, self.title) if part)

    @classmethod
    def from_api(cls, data: dict[str, Any], section: str, now: datetime) -> Self:
        """Create a coupon from an entry of the coupon list."""
        start = to_moment(data["validity"]["start"])
        end = to_moment(data["validity"]["end"])
        discount = data.get("discount") or {}
        return cls(
            id=str(data["id"]),
            title=data["title"],
            discount=discount.get("title"),
            description=discount.get("description"),
            end=end,
            active=data["isActivated"] is True,
            can_activate=section in _OWN_STORE_SECTIONS
            and start <= now <= end
            and _needs_no_choice(data),
        )


def _needs_no_choice(data: dict[str, Any]) -> bool:
    """Return whether a coupon can be activated without a further step in the app."""
    return not (
        data["isActivated"]
        or data.get("isProcessing")
        or (data.get("availability") or {}).get("apologizeStatus")
        or (data.get("levels") or {}).get("isLocked")
        or data.get("groups")  # the user has to choose articles
        or data.get("type") in ("Assignable", "AssignablePromotion")
    )


@dataclass(frozen=True, slots=True)
class Offer:
    """A weekly offer of a store."""

    title: str
    brand: str | None
    price: float | str | None
    old_price: float | str | None
    discount: str | None
    packaging: str | None
    price_per_unit: str | None
    start: datetime
    end: datetime
    image: str | None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Self:
        """Create an offer from the offers endpoint."""
        box = data.get("priceBox") or {}

        def price(part: str) -> float | str | None:
            number = box.get(f"{part}PartNumeric")
            return number if number is not None else box.get(f"{part}PartString")

        return cls(
            title=data["title"],
            brand=data.get("brand"),
            price=price("large"),
            old_price=price("small"),
            discount=box.get("discountMessage"),
            packaging=data.get("packaging"),
            price_per_unit=data.get("pricePerUnit"),
            start=to_moment(data["startValidityDateUTC"]),
            end=to_moment(data["endValidityDateUTC"]),
            image=data.get("imageUrl"),
        )


@dataclass(frozen=True, slots=True)
class Store:
    """A Lidl store."""

    key: str
    label: str

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Self:
        """Create a store from the store list."""
        parts = (data.get("postalCode"), data.get("locality"), data.get("address"))
        return cls(
            key=data["storeKey"],
            label=", ".join(part for part in parts if part) or data["storeKey"],
        )


@dataclass(slots=True)
class ShoppingList:
    """A shopping list of the app.

    The items stay as Lidl sends them, because a change has to send the complete item
    back, including fields this integration does not use.
    """

    id: str
    title: str | None
    items: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Product:
    """A product found with the search for the shopping list."""

    id: str
    title: str
    brand: str | None
    packaging: str | None
    price: float | None
    currency: str | None
    old_price: float | None
    discount: str | None
    deposit: float | None
    price_without_deposit: float | None
    lidl_plus_price: float | str | None
    lidl_plus_discount: str | None
    lidl_plus_start: datetime | None
    lidl_plus_end: datetime | None
    image: str | None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Self:
        """Create a product from a search result. Only id and title are certain."""
        price = data.get("price") or {}
        offer = price.get("lidlPlusOffer") or {}
        images = data.get("images") or {}
        offer_price = offer.get("largePartNumeric")
        return cls(
            id=data["id"],
            title=data["title"],
            brand=data.get("brand"),
            packaging=data.get("packaging"),
            price=price.get("price"),
            currency=price.get("currency"),
            old_price=price.get("oldPrice"),
            discount=price.get("discount"),
            deposit=price.get("deposit"),
            price_without_deposit=price.get("priceWithoutDeposit"),
            lidl_plus_price=offer_price
            if offer_price is not None
            else offer.get("largePartString"),
            lidl_plus_discount=offer.get("discountMessage"),
            lidl_plus_start=to_moment(offer["startValidityDateUtc"]) if offer else None,
            lidl_plus_end=to_moment(offer["endValidityDateUtc"]) if offer else None,
            image=(images.get("medium") or {}).get("url"),
        )
