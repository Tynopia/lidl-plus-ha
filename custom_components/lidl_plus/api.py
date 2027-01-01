"""Client for the private API of the Lidl Plus app.

Addresses, parameters, headers and bodies were read from the official Android app
17.14.25 (Google Play). The user signs in on Lidl's own website (OAuth 2.0 with PKCE),
so this client only ever sees a one-time code and the tokens, never the password.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
import hashlib
import json
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit
import uuid

import aiohttp

from .const import (
    CONF_ACCESS_TOKEN,
    CONF_ACCESS_TOKEN_EXPIRES,
    CONF_REFRESH_TOKEN,
    LOGGER,
)
from .models import (
    Coupon,
    Marketplace,
    Offer,
    PointsSummary,
    Product,
    Receipt,
    ReceiptDetail,
    Reward,
    ShoppingList,
    Store,
    to_moment,
)

ACCOUNTS_URL = "https://accounts.lidl.com"
AUTHORIZE_URL = f"{ACCOUNTS_URL}/connect/authorize"
TOKEN_URL = f"{ACCOUNTS_URL}/connect/token"
USERINFO_URL = f"{ACCOUNTS_URL}/connect/userinfo"
COUPONS_URL = "https://coupons.lidlplus.com/app/api"
OFFERS_URL = "https://offers.lidlplus.com/app/api/v4"
POINTS_URL = "https://mypoints.lidl.com/mobile-bff/api"
PRODUCTS_URL = "https://productshowcase.lidlplus.com/products/v3"
PROFILE_URL = "https://profile.lidlplus.com/api/v1"
SEGMENTS_URL = "https://segments.lidlplus.com/api/v1/usersegments"
SHOPPING_LIST_URL = "https://shopping-list.lidlplus.com/api"
STORES_URL = "https://stores.lidlplus.com/api"
TICKETS_URL = "https://tickets.lidlplus.com/api/v3"

# Fixed identifiers of the public app, not personal secrets.
CLIENT_ID = "LidlPlusNativeClient"
CLIENT_SECRET = "secret"
REDIRECT_URI = "com.lidlplus.app://callback"
SCOPE = "openid profile offline_access lpprofile lpapis"

APP_VERSION = "17.14.25"
USER_AGENT = "ha-lidl-plus"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20)
MAX_REWARD_PAGES = 20
MAX_ITEM_QUANTITY = 99

# The fields the app sends for an item. It also reads "price" and "packaging", but
# never sends them back.
_FREE_TEXT_FIELDS = frozenset(
    {
        "type",
        "title",
        "quantity",
        "isChecked",
        "id",
        "comment",
        "country",
        "lastUpdate",
        "productSource",
    }
)
_ITEM_FIELDS = _FREE_TEXT_FIELDS | {
    "brand",
    "productId",
    "images",
    "category",
    "couponId",
    "offerId",
}

_CALLBACK = re.compile(re.escape(REDIRECT_URI) + r"/?\?[^\s'\"<>\\]+")


class LidlPlusError(Exception):
    """Base error of the client."""


class LidlPlusConnectionError(LidlPlusError):
    """Lidl could not be reached."""


class LidlPlusResponseError(LidlPlusError):
    """Lidl gave an unexpected answer."""

    def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
        """Initialize the error."""
        super().__init__(message)
        self.status = status
        self.body = body

    @property
    def sign_in_ended(self) -> bool:
        """Return if the token server no longer knows the sign-in.

        Like in the app, every other error is a problem that can go away.
        """
        try:
            answer = json.loads(self.body)
        except ValueError:
            return False
        return isinstance(answer, dict) and answer.get("error") == "invalid_grant"


class LidlPlusBlockedError(LidlPlusResponseError):
    """Lidl refuses requests; do not push on."""


class LidlPlusAuthError(LidlPlusError):
    """The sign-in is not valid (any more)."""


class LoginAttempt:
    """One sign-in with its own PKCE verifier."""

    def __init__(self, country: str, language: str) -> None:
        """Prepare the address the user has to open."""
        self.verifier = secrets.token_urlsafe(64)
        self.state = secrets.token_urlsafe(16)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(self.verifier.encode()).digest()
        )
        self.url = f"{AUTHORIZE_URL}?" + urlencode(
            {
                "client_id": CLIENT_ID,
                "response_type": "code",
                "scope": SCOPE,
                "redirect_uri": REDIRECT_URI,
                "code_challenge": challenge.decode().rstrip("="),
                "code_challenge_method": "S256",
                "state": self.state,
                "nonce": secrets.token_urlsafe(16),
                "Country": country,
                "language": f"{language.upper()}-{country}",
                "force": "false",
                "track": "false",
            }
        )

    def parse_callback(self, text: str) -> str:
        """Return the one-time code, or raise ValueError for a wrong address."""
        if not (match := _CALLBACK.search(text)):
            raise ValueError("no callback address")
        query = parse_qs(urlsplit(match[0]).query)
        if query.get("state") != [self.state] or not query.get("code"):
            raise ValueError("callback of another sign-in")
        return query["code"][0]


def _jwt_subject(token: str | None) -> str | None:
    """Return the account id in a token that came straight from Lidl over TLS."""
    if not token or token.count(".") != 2:
        return None
    payload = token.split(".")[1]
    try:
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
    except binascii.Error, ValueError:
        return None
    subject = claims.get("sub") if isinstance(claims, dict) else None
    return str(subject) if subject else None


class LidlPlusClient:
    """Asynchronous Lidl Plus client."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        country: str,
        language: str,
        device_id: str,
        tokens: Mapping[str, Any] | None = None,
        on_new_tokens: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._country = country
        self._language = language.upper()
        self._device_id = device_id
        self._on_new_tokens = on_new_tokens
        tokens = tokens or {}
        self._access_token: str | None = tokens.get(CONF_ACCESS_TOKEN)
        self._access_token_expires: float = tokens.get(CONF_ACCESS_TOKEN_EXPIRES, 0)
        self._token_lock = asyncio.Lock()
        self._segments: str | None = None
        self.refresh_token: str | None = tokens.get(CONF_REFRESH_TOKEN)
        self.account_id: str | None = None
        self.store_code: str | None = None
        self._zones: dict[str, str | None] = {}

    # --- Requests -----------------------------------------------------------------

    async def _request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        *,
        params: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Any:
        host = urlsplit(url).hostname
        try:
            async with self._session.request(
                method,
                url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": USER_AGENT,
                    **headers,
                },
                params=params,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,  # never carry a token to another address
                **kwargs,
            ) as response:
                status = response.status
                body = await response.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise LidlPlusConnectionError(f"{host}: {type(err).__name__}") from err

        # Messages name only the host: a path can contain personal identifiers.
        if not 200 <= status < 300:
            LOGGER.debug("%s %s: status %s, %.500s", method, host, status, body)
        if status in (403, 429):
            raise LidlPlusBlockedError(f"{host} refused the request ({status})", status)
        if not 200 <= status < 300:
            raise LidlPlusResponseError(
                f"{host} answered with status {status}", status, body
            )
        if not body.strip():
            return None
        if body.strip().isdecimal():
            return body.strip()  # a card number, which can start with zeros
        try:
            return json.loads(body)
        except ValueError as err:
            raise LidlPlusResponseError(f"{host} did not answer with JSON") from err

    async def _call(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Make an authenticated request; renew a rejected access token once.

        Only the token server decides whether the user has to sign in again. A service
        that rejects even a new token has a problem of its own.
        """
        for attempt in range(2):
            token = await self._async_access_token()
            try:
                return await self._request(
                    method,
                    url,
                    {
                        "Authorization": f"Bearer {token}",
                        "Accept-Language": self._language,
                        "App": "com.lidl.eci.lidlplus",
                        "App-Version": APP_VERSION,
                        "Operating-System": "Android",
                        **(headers or {}),
                    },
                    **kwargs,
                )
            except LidlPlusResponseError as err:
                if err.status != 401 or attempt:
                    raise
                if self._access_token == token:
                    self._access_token = None
        raise AssertionError("unreachable")

    async def _async_token_request(self, data: dict[str, str]) -> str:
        """Get new tokens and return the access token."""
        answer = await self._request(
            "POST",
            TOKEN_URL,
            {
                "Authorization": "Basic "
                + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
            },
            data=data,
        )
        if not isinstance(answer, dict) or not answer.get("access_token"):
            raise LidlPlusResponseError("The token answer has an unknown format")
        self._access_token = answer["access_token"]
        self._access_token_expires = (
            time.time() + int(answer.get("expires_in") or 600) - 60
        )
        self._segments = None
        self.account_id = (
            _jwt_subject(answer.get("id_token"))
            or _jwt_subject(self._access_token)
            or self.account_id
        )
        # The old refresh token is invalid from now on, so save the new one at once.
        self.refresh_token = answer.get("refresh_token") or self.refresh_token
        if self._on_new_tokens:
            self._on_new_tokens(self.tokens)
        return str(answer["access_token"])

    @property
    def tokens(self) -> dict[str, Any]:
        """Return the tokens to save.

        The app also keeps the access token and uses it until it expires, instead of
        asking for a new one right after the sign-in and at every start.
        """
        return {
            CONF_REFRESH_TOKEN: self.refresh_token,
            CONF_ACCESS_TOKEN: self._access_token,
            CONF_ACCESS_TOKEN_EXPIRES: self._access_token_expires,
        }

    async def _async_access_token(self) -> str:
        async with self._token_lock:
            if self._access_token and time.time() < self._access_token_expires:
                return self._access_token
            if not self.refresh_token:
                raise LidlPlusAuthError("Not signed in")
            try:
                return await self._async_token_request(
                    {"grant_type": "refresh_token", "refresh_token": self.refresh_token}
                )
            except LidlPlusBlockedError:
                raise
            except LidlPlusResponseError as err:
                if err.sign_in_ended:
                    raise LidlPlusAuthError("The sign-in has expired") from err
                # Nothing works without a token, so this is not about one part only.
                raise LidlPlusConnectionError(str(err)) from err

    async def async_login(self, attempt: LoginAttempt, code: str) -> None:
        """Trade the one-time code for tokens."""
        try:
            await self._async_token_request(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": REDIRECT_URI,
                    "code_verifier": attempt.verifier,
                }
            )
        except LidlPlusResponseError as err:
            if err.status in (400, 401):
                raise LidlPlusAuthError("Lidl refused the code") from err
            raise
        if not self.refresh_token:
            raise LidlPlusResponseError("Lidl did not send a refresh token")

    async def _async_segment_headers(self) -> dict[str, str]:
        """Return the segments of the user, which decide on personal coupons."""
        await self._async_access_token()  # a new token clears the segments
        if self._segments is None:
            try:
                answer = await self._call("GET", f"{SEGMENTS_URL}/{self._country}")
            except LidlPlusBlockedError:
                raise
            except LidlPlusResponseError:
                answer = []
            self._segments = ",".join(str(item) for item in answer or [])
        return {"Segment-Ids": self._segments} if self._segments else {}

    # --- Account ------------------------------------------------------------------

    async def async_get_loyalty_number(self) -> str:
        """Return the number of the Lidl Plus card."""
        answer = await self._call("GET", f"{PROFILE_URL}/{self._country}/loyalty")
        if not isinstance(answer, str):
            raise LidlPlusResponseError("The card number has an unknown format")
        return answer

    async def async_get_user_info(self) -> dict[str, Any]:
        """Return the profile claims of the account."""
        answer = await self._call("GET", USERINFO_URL)
        if not isinstance(answer, dict):
            raise LidlPlusResponseError("The profile has an unknown format")
        return answer

    # --- Points -------------------------------------------------------------------

    async def async_get_points(self) -> PointsSummary:
        """Return the points balance."""
        return PointsSummary.from_api(
            await self._call(
                "GET",
                f"{POINTS_URL}/v2/{self._country}/summary",
                headers=await self._async_segment_headers(),
            )
        )

    async def async_get_marketplace(self, store: str) -> Marketplace:
        """Return all rewards. This never spends points."""
        headers = await self._async_segment_headers()
        rewards: dict[str, Reward] = {}
        for page_number in range(1, MAX_REWARD_PAGES + 1):
            page = await self._call(
                "GET",
                f"{POINTS_URL}/v10/{self._country}/marketplace/all",
                headers=headers,
                params={
                    "languageCode": self._language,
                    "storeId": store,
                    "page": str(page_number),
                    "include": "items",
                    "withPreviousPages": "false",
                },
            )
            for item in page["items"]:
                reward = Reward.from_api(item)
                rewards[reward.id] = reward
            if not page["items"] or len(rewards) >= page["total"]:
                break
        expiration = page.get("nextExpirationDate")
        return Marketplace(
            rewards=list(rewards.values()),
            points_to_expire=int(page.get("pointsToExpire") or 0),
            next_expiration=to_moment(expiration) if expiration else None,
        )

    # --- Receipts -----------------------------------------------------------------

    async def async_get_receipts(self, year_offset: int = 0) -> list[Receipt]:
        """Return the receipts of one calendar year; 0 is the current year."""
        answer = await self._call(
            "GET",
            f"{TICKETS_URL}/{self._country}/tickets",
            params={"yearOffset": str(year_offset)},
        )
        return [Receipt.from_api(item) for item in _as_list(answer)]

    async def async_get_receipt(self, receipt_id: str) -> ReceiptDetail:
        """Return the articles of one receipt."""
        answer = await self._call(
            "GET",
            f"{TICKETS_URL}/{self._country}/tickets/{quote(receipt_id, safe='')}",
        )
        return ReceiptDetail.from_api(receipt_id, answer)

    # --- Coupons and offers -------------------------------------------------------

    async def async_get_coupons(self, store: str | None) -> list[Coupon]:
        """Return all coupons."""
        headers = {**await self._async_segment_headers(), "Country": self._country}
        if store:
            headers["Store-Id"] = store
            if zone := await self._async_get_zone(store):
                headers["Zone"] = zone
        answer = await self._call(
            "GET", f"{COUPONS_URL}/v4/promotionslist", headers=headers
        )
        LOGGER.debug(
            "Coupons: %s", {s["name"]: len(s["promotions"]) for s in answer["sections"]}
        )
        now = datetime.now(UTC)
        coupons = {
            coupon.id: coupon
            for section in answer["sections"]
            for data in section["promotions"]
            for coupon in (Coupon.from_api(data, section["name"], now),)
        }
        LOGGER.debug(
            "Coupons to activate: %s, active: %s",
            sum(coupon.can_activate for coupon in coupons.values()),
            sum(coupon.active for coupon in coupons.values()),
        )
        return list(coupons.values())

    async def _async_get_zone(self, store: str) -> str | None:
        """Return the zone of a store. Public, so sent without the sign-in."""
        if store not in self._zones:
            try:
                answer = await self._request(
                    "GET",
                    f"{STORES_URL}/v5/{self._country}/details",
                    {"Accept-Language": self._language, "storesIds": store},
                )
            except LidlPlusBlockedError:
                raise
            except LidlPlusResponseError:
                return None  # the coupons also come without it
            details = answer[0] if isinstance(answer, list) and answer else None
            self._zones[store] = (
                details.get("zone") if isinstance(details, dict) else None
            )
        return self._zones[store]

    async def async_set_coupon(self, coupon_id: str, active: bool) -> None:
        """Activate or deactivate a coupon."""
        url = f"{COUPONS_URL}/v2/promotions/{quote(coupon_id, safe='')}/activation"
        headers = {"Country": self._country, "Action-Location": "CouponList"}
        if active:
            await self._call(
                "POST", url, headers=headers, json={"articleSelection": []}
            )
        else:
            await self._call("DELETE", url, headers=headers)

    async def async_get_offers(self, store: str) -> list[Offer]:
        """Return the weekly offers of a store. Public, so sent without the sign-in."""
        answer = await self._request(
            "GET",
            f"{OFFERS_URL}/{self._country}/{quote(store, safe='')}/offers",
            {"Accept-Language": self._language},
        )
        return [Offer.from_api(item) for item in answer["offers"]]

    async def async_get_stores(self) -> list[Store]:
        """Return all stores of the country. Public, so sent without the sign-in."""
        answer = await self._request(
            "GET",
            f"{STORES_URL}/v4/{self._country}",
            {"Accept-Language": self._language},
        )
        return [Store.from_api(item) for item in _as_list(answer)]

    # --- Shopping lists -----------------------------------------------------------

    def _shopping_list_headers(self) -> dict[str, str]:
        headers = {
            "Country": self._country,
            "DeviceId": self._device_id,
            # The app draws this number (1 to 100) once per installation.
            "Target-Audience": str(uuid.UUID(self._device_id).int % 100 + 1),
        }
        if self.store_code:
            headers["Store-Id"] = self.store_code
        return headers

    async def async_get_shopping_lists(self) -> list[ShoppingList]:
        """Return all shopping lists with their items."""
        answer = await self._call(
            "GET",
            f"{SHOPPING_LIST_URL}/v4/lists",
            headers=self._shopping_list_headers(),
        )
        lists = []
        for data in answer["lists"]:
            shopping_list = ShoppingList(str(data["id"]), data.get("title"))
            shopping_list.items = await self._async_sync_list(shopping_list.id)
            lists.append(shopping_list)
        return lists

    async def _async_sync_list(
        self,
        list_id: str,
        *,
        items: list[dict[str, Any]] | None = None,
        order: list[str] | None = None,
        deleted: list[dict[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """Send changes and return the resulting items; without changes it only reads.

        There is no request that only reads the items. The app always sends its changes
        and gets the whole list back; without local items it sends empty lists.
        """
        answer = await self._call(
            "PATCH",
            f"{SHOPPING_LIST_URL}/v5/lists/{quote(list_id, safe='')}",
            headers={
                **self._shopping_list_headers(),
                "Content-Type": "application/json; charset=UTF-8",
            },
            json={
                # The app leaves out empty fields instead of sending null.
                "items": [
                    {
                        key: value
                        for key, value in item.items()
                        if key in _ITEM_FIELDS and value is not None
                    }
                    for item in items or []
                ],
                "list": {"itemIds": order or [], "deletedItems": deleted or []},
            },
        )
        result = _as_list(answer["items"])
        if not all(isinstance(item, dict) and item.get("id") for item in result):
            raise LidlPlusResponseError("The shopping list has an unknown format")
        ids = (answer.get("list") or {}).get("itemIds") or []
        position = {item_id: index for index, item_id in enumerate(ids)}
        return sorted(result, key=lambda item: position.get(item["id"], len(position)))

    async def async_add_list_item(
        self, list_id: str, title: str, quantity: int = 1, comment: str | None = None
    ) -> list[dict[str, Any]]:
        """Add an item in free text and return the resulting items."""
        # Read first, so that items just added on a phone keep their place.
        current = await self._async_sync_list(list_id)
        item: dict[str, Any] = {
            "type": "FreeText",
            "id": str(uuid.uuid4()),
            "title": title,
            "quantity": quantity,
            "isChecked": False,
            "country": self._country,
            "productSource": "SHOPPINGLIST_SEARCH",
            "lastUpdate": _next_update(None),
        }
        if comment:
            item["comment"] = comment
        return await self._async_sync_list(
            list_id, items=[item], order=[*(i["id"] for i in current), item["id"]]
        )

    async def async_search_products(self, store: str, query: str) -> list[Product]:
        """Return the products of a store that can be put on a shopping list."""
        path = f"v5/{self._country}/store/{quote(store, safe='')}/search"
        answer = await self._call(
            "GET",
            f"{SHOPPING_LIST_URL}/{path}",
            headers=self._shopping_list_headers(),
            params={"q": query},
        )
        if answer is None:
            return []
        return [Product.from_api(item) for item in answer["results"]]

    async def async_get_product(
        self, store: str, product_id: str
    ) -> dict[str, Any] | None:
        """Return what a list item needs. Public, so sent without the sign-in."""
        answer = await self._request(
            "GET",
            f"{PRODUCTS_URL}/{self._country}/{quote(store, safe='')}/addtoinfo",
            {"Accept-Language": self._language},
            params={"productIds": product_id},
        )
        products = _as_list(answer)
        return products[0] if products else None

    async def async_add_list_product(
        self, list_id: str, product: dict[str, Any], quantity: int
    ) -> list[dict[str, Any]]:
        """Add a product and return the resulting items.

        Like in the app, a product that is already on the list gets a higher quantity.
        """
        current = await self._async_sync_list(list_id)
        for item in current:
            if (
                item.get("productId") == product["id"]
                and item.get("country") == self._country
            ):
                changed = {
                    **item,
                    "quantity": min(item["quantity"] + quantity, MAX_ITEM_QUANTITY),
                    "isChecked": False,
                    "lastUpdate": _next_update(item.get("lastUpdate")),
                }
                return await self._async_sync_list(
                    list_id, items=[changed], order=[i["id"] for i in current]
                )
        images = product.get("images") or [None]
        item = {
            "type": "ProductCatalog",
            "id": str(uuid.uuid4()),
            "title": product["title"],
            "quantity": quantity,
            "isChecked": False,
            "brand": product.get("brand"),
            "productId": product["id"],
            "images": images[0],
            "category": product.get("category"),
            "country": self._country,
            "productSource": "SHOPPINGLIST_SEARCH",
            "lastUpdate": _next_update(None),
        }
        return await self._async_sync_list(
            list_id, items=[item], order=[*(i["id"] for i in current), item["id"]]
        )

    async def async_update_list_item(
        self, list_id: str, item_id: str, changes: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Change fields of an item and return the resulting items."""
        current = await self._async_sync_list(list_id)
        for item in current:
            if item["id"] == item_id:
                changed = {
                    **item,
                    **changes,
                    "lastUpdate": _next_update(item.get("lastUpdate")),
                }
                if changed["title"] != item["title"]:
                    # Another name is another thing: it must not stay linked to the
                    # product from Lidl's catalog that was chosen in the app.
                    changed = {
                        key: value
                        for key, value in changed.items()
                        if key in _FREE_TEXT_FIELDS
                    } | {"type": "FreeText"}
                return await self._async_sync_list(
                    list_id, items=[changed], order=[i["id"] for i in current]
                )
        raise LidlPlusResponseError("The item is no longer on the shopping list", 404)

    async def async_delete_list_items(
        self, list_id: str, item_ids: list[str]
    ) -> list[dict[str, Any]]:
        """Delete items and return the resulting items."""
        current = await self._async_sync_list(list_id)
        deleted = [
            {"itemId": item["id"], "lastUpdate": _next_update(item.get("lastUpdate"))}
            for item in current
            if item["id"] in item_ids
        ]
        if not deleted:
            return current
        return await self._async_sync_list(
            list_id,
            order=[i["id"] for i in current if i["id"] not in item_ids],
            deleted=deleted,
        )

    async def async_move_list_item(
        self, list_id: str, item_id: str, previous_id: str | None
    ) -> list[dict[str, Any]]:
        """Move an item below another one, or to the top."""
        current = await self._async_sync_list(list_id)
        order = [item["id"] for item in current if item["id"] != item_id]
        order.insert(
            order.index(previous_id) + 1 if previous_id in order else 0, item_id
        )
        return await self._async_sync_list(list_id, order=order)


def _as_list(answer: Any) -> list[Any]:
    if not isinstance(answer, list):
        raise LidlPlusResponseError("A list has an unknown format")
    return answer


def _next_update(previous: str | None) -> str:
    """Return the current time as the app writes it: UTC without an offset.

    It is always later than the previous change, also when a phone's clock is ahead.
    """
    now = datetime.now(UTC)
    if previous:
        now = max(now, to_moment(previous) + timedelta(milliseconds=1))
    return now.astimezone(UTC).replace(tzinfo=None).isoformat(timespec="milliseconds")
