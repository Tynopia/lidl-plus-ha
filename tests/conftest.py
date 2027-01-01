"""A stand-in for Lidl's servers.

The answers have the fields the Android app 17.14.25 reads; all values are invented.
"""

from __future__ import annotations

import base64
from collections.abc import Generator
import json
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.lidl_plus.const import DOMAIN

ACCOUNT = "00000000-0000-0000-0000-000000000001"
DEVICE_ID = "00000000-0000-0000-0000-00000000002a"
LIST_ID = "list-1"


def _jwt(claims: dict[str, Any]) -> str:
    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(claims)}.signature"


def receipt(receipt_id: str, date: str, total: float, saved: float = 0) -> dict:
    """Return an entry of the receipt list."""
    return {
        "id": receipt_id,
        "isFavorite": False,
        "date": date,
        "totalAmount": total,
        "savings": saved,
        "articlesCount": 3,
        "couponsUsedCount": 1,
        "returns": [],
        "isHtml": False,
        "vendor": None,
        "origin": "Store",
    }


def coupon(coupon_id: str, title: str, **changes: Any) -> dict:
    """Return an entry of the coupon list."""
    return {
        "id": coupon_id,
        "promotionId": f"p-{coupon_id}",
        "title": title,
        "type": "Standard",
        "discount": {"title": "-20%", "description": "Per article"},
        "validity": {
            "start": "2026-12-01T00:00:00+01:00",
            "end": "2027-01-31T23:59:59+01:00",
        },
        "availability": {"apologizeStatus": False},
        "isActivated": False,
        "isProcessing": False,
        "channels": ["Store"],
        "groups": [],
        **changes,
    }


class FakeLidl:
    """Answers requests and keeps state, so that writing can be tested."""

    def __init__(self) -> None:
        """Start with a small account."""
        self.calls: list[tuple[str, str, Any, dict[str, str]]] = []
        self.failures: dict[str, int | Exception] = {}
        self.odd_answers: dict[str, Any] = {}
        self.rejected_once: set[str] = set()
        self.refresh_token = "refresh-1"
        self.token_error: tuple[int, Any] | None = None
        self.code = "one-time-code"
        self.subject = ACCOUNT
        self.receipts = {
            0: [
                receipt("r3", "2026-12-30T09:15:00+00:00", 12.5, 2.0),
                receipt("r2", "2026-12-02T18:40:00+00:00", 30.0),
            ],
            1: [receipt("r1", "2025-06-01T10:00:00+00:00", 7.25)],
        }
        self.details: dict[str, dict] = {
            "r3": {
                "id": "r3",
                "store": {"id": "DE0001", "name": "Teststadt"},
                "currency": {"code": "EUR", "symbol": "€"},
                "collectingModel": {"points": 12, "arePointsAvailable": True},
                "itemsLine": [
                    {
                        "name": "Milk",
                        "quantity": "2",
                        "isWeight": False,
                        "currentUnitPrice": "1,25",
                        "originalAmount": "2,50",
                        "codeInput": "0001",
                        "discounts": [{"description": "Lidl Plus", "amount": "-0,50"}],
                        "deposit": {
                            "description": "Deposit",
                            "amount": "0,30",
                            "quantity": 2,
                        },
                    }
                ],
                "items": [],
            },
            "r2": {
                "id": "r2",
                "store": {"id": "DE0001", "name": "Teststadt"},
                "htmlPrintedReceipt": "<html><style>x{}</style><body>"
                "<pre>Bread      1,99 A\n<b>Total &amp; more</b></pre></body></html>",
            },
        }
        self.sections = [
            {
                "name": "AllStores",
                "promotions": [
                    coupon("c1", "Bananas"),
                    coupon("c2", "Cheese", isActivated=True),
                    coupon("c3", "Pick one", groups=[{"id": "g"}]),
                ],
            },
            {"name": "OnlineShop", "promotions": [coupon("c4", "Drill")]},
        ]
        self.products: list[dict[str, Any]] = [
            {
                "id": "p1_DE",
                "title": "Whole milk",
                "brand": "Milbona",
                "images": {
                    "medium": {"url": "https://example.com/m.png"},
                    "aiGenerated": False,
                },
                "category": {"merchandiseFamilyId": "10"},
                "packaging": "1 l",
                "price": {
                    "price": 1.24,
                    "currency": "EUR",
                    "priceWithoutDeposit": 1.09,
                    "deposit": 0.15,
                    "discount": "-10%",
                    "oldPrice": 1.39,
                    "lidlPlusOffer": {
                        "startValidityDateUtc": "2026-12-27T23:00:00Z",
                        "endValidityDateUtc": "2027-01-02T22:59:59Z",
                        "largePartNumeric": 0.99,
                        "discountMessage": "-28%",
                    },
                },
            },
            {"id": "p2_DE", "title": "Oat drink"},
        ]
        self.items: list[dict[str, Any]] = [
            {
                "type": "FreeText",
                "title": "Butter",
                "quantity": 1,
                "isChecked": False,
                "id": "i1",
                "lastUpdate": "2026-12-29T10:00:00.000",
            }
        ]

    def of(self, method: str, part: str) -> list[tuple[str, str, Any, dict[str, str]]]:
        """Return the matching requests."""
        return [c for c in self.calls if c[0] == method and part in c[1]]

    def _token(self, data: dict[str, str]) -> tuple[int, Any]:
        if self.token_error:
            return self.token_error
        if data["grant_type"] == "authorization_code":
            if data["code"] != self.code:
                return 400, {"error": "invalid_grant"}
        elif data["refresh_token"] != self.refresh_token:
            return 400, {"error": "invalid_grant"}
        number = int(self.refresh_token.rsplit("-", 1)[1]) + 1
        self.refresh_token = f"refresh-{number}"
        return 200, {
            "access_token": f"access-{number}",
            "refresh_token": self.refresh_token,
            "id_token": _jwt({"sub": self.subject}),
            "expires_in": 1200,
        }

    def _sync(self, body: dict[str, Any]) -> dict[str, Any]:
        order = body["list"]["itemIds"]
        for deleted in body["list"]["deletedItems"]:
            self.items = [i for i in self.items if i["id"] != deleted["itemId"]]
        for item in body["items"]:
            known = [i["id"] for i in self.items]
            if item["id"] in known:
                self.items[known.index(item["id"])] = item
            else:
                self.items.append(item)
        if order:
            self.items.sort(key=lambda item: order.index(item["id"]))
        return {"items": self.items, "list": None}

    def answer(self, method: str, url: URL, body: Any) -> tuple[int, Any]:
        """Return status and body for a request."""
        path = url.path
        for part in self.rejected_once:
            if part in str(url):
                self.rejected_once.remove(part)
                return 401, {}
        for part, failure in self.failures.items():
            if part in str(url):
                if isinstance(failure, Exception):
                    raise failure
                return failure, {}
        for part, odd in self.odd_answers.items():
            if part in str(url):
                return 200, odd
        match url.host:
            case "accounts.lidl.com" if path == "/connect/token":
                return self._token(body)
            case "accounts.lidl.com":
                return 200, {"sub": self.subject, "given_name": "Test"}
            case "tickets.lidlplus.com" if path.endswith("/tickets"):
                return 200, self.receipts.get(int(url.query["yearOffset"]), [])
            case "tickets.lidlplus.com":
                return 200, self.details[path.rsplit("/", 1)[1]]
            case "mypoints.lidl.com" if path.endswith("/summary"):
                return 200, {
                    "expired": 0,
                    "total": 761,
                    "upcoming": 5,
                    "ratio": 1,
                    "campaigns": [],
                }
            case "mypoints.lidl.com":
                rewards = [
                    ("w1", "Coffee", 500, "Available", True),
                    ("w2", "Voucher", 9000, "InsufficientPoints", False),
                ]
                return 200, {
                    "items": [
                        {
                            "id": i,
                            "summary": name,
                            "points": points,
                            "state": state,
                            "exchangeButtonIsEnabled": enabled,
                            "isDisabled": False,
                            "isBlocked": False,
                        }
                        for i, name, points, state, enabled in rewards
                    ],
                    "total": 2,
                    "availablePoints": 761,
                    "pointsToExpire": 40,
                    "nextExpirationDate": "2027-01-31T22:59:59Z",
                }
            case "segments.lidlplus.com":
                return 200, ["s1", "s2"]
            case "profile.lidlplus.com":
                return 200, "0012345678"
            case "coupons.lidlplus.com" if path.endswith("/activation"):
                for section in self.sections:
                    for promotion in section["promotions"]:
                        if promotion["id"] == path.split("/")[-2]:
                            promotion["isActivated"] = method == "POST"
                return 204, None
            case "coupons.lidlplus.com":
                return 200, {"sections": self.sections}
            case "offers.lidlplus.com":
                return 200, {
                    "totalOffers": 1,
                    "offers": [
                        {
                            "id": "o1",
                            "title": "Apples",
                            "startValidityDateUTC": "2026-12-27T23:00:00Z",
                            "endValidityDateUTC": "2027-01-02T22:59:59Z",
                            "priceBox": {
                                "largePartNumeric": 1.99,
                                "smallPartNumeric": 2.49,
                            },
                        }
                    ],
                }
            case "stores.lidlplus.com" if path == "/api/v5/DE/details":
                return 200, [{"storeKey": "DE0001", "zone": "DE1"}]
            case "stores.lidlplus.com":
                assert path == "/api/v4/DE"
                return 200, [{"storeKey": "DE0001", "locality": "Teststadt"}]
            case "shopping-list.lidlplus.com" if path.endswith("/search"):
                assert path == "/api/v5/DE/store/DE0001/search"
                return 200, {"results": self.products}
            case "productshowcase.lidlplus.com":
                assert path == "/products/v3/DE/DE0001/addtoinfo"
                if url.query["productIds"] != "p1_DE":
                    return 200, []
                product = {**self.products[0], "images": [self.products[0]["images"]]}
                product.pop("price")
                return 200, [product]
            case "shopping-list.lidlplus.com" if path == "/api/v4/lists":
                return 200, {"lists": [{"id": LIST_ID, "title": "Weekly"}]}
            case "shopping-list.lidlplus.com":
                assert (method, path) == ("PATCH", f"/api/v5/lists/{LIST_ID}")
                return 200, self._sync(body)
        raise AssertionError(f"unexpected request: {method} {url}")


@pytest.fixture(autouse=True)
def _custom_integrations(recorder_mock: None, enable_custom_integrations: None) -> None:
    """Allow loading the integration; it needs the recorder."""


@pytest.fixture
def lidl(aioclient_mock: AiohttpClientMocker) -> Generator[FakeLidl]:
    """Send every request to the stand-in."""
    fake = FakeLidl()

    async def request(
        method: str, url: str, *, headers: dict[str, str], **kwargs: Any
    ) -> AiohttpClientMockResponse:
        assert kwargs["allow_redirects"] is False
        full = URL(url).update_query(kwargs.get("params") or {})
        body = kwargs.get("json", kwargs.get("data"))
        fake.calls.append((method, str(full), body, headers))
        status, answer = fake.answer(method, full, body)
        if isinstance(answer, bytes):
            text = answer.decode()
        else:
            text = "" if answer is None else json.dumps(answer)
        return AiohttpClientMockResponse(method, full, status, text=text)

    class Session:
        def request(self, method: str, url: str, **kwargs: Any) -> Any:
            class Context:
                async def __aenter__(self) -> AiohttpClientMockResponse:
                    return await request(method, url, **kwargs)

                async def __aexit__(self, *args: object) -> None:
                    return None

            return Context()

    with (
        patch(
            "custom_components.lidl_plus.async_get_clientsession",
            return_value=Session(),
        ),
        patch(
            "custom_components.lidl_plus.config_flow.async_get_clientsession",
            return_value=Session(),
        ),
    ):
        yield fake


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return an entry that is not set up yet."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Lidl Plus",
        unique_id=ACCOUNT,
        data={
            "country": "DE",
            "language": "de",
            "device_id": DEVICE_ID,
            "refresh_token": "refresh-1",
        },
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def loaded(
    hass: HomeAssistant, entry: MockConfigEntry, lidl: FakeLidl
) -> MockConfigEntry:
    """Set up the integration on a fixed day."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def callback_url(login_url: str, code: str = "one-time-code") -> str:
    """Return the address Lidl answers with for a sign-in address."""
    state = parse_qs(URL(login_url).raw_query_string)["state"][0]
    return f"com.lidlplus.app://callback?code={code}&state={state}&session_state=x"
