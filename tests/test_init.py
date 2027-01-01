"""Tests for entities, statistics, actions and errors."""

from datetime import UTC, datetime
from typing import Any

import aiohttp
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.lidl_plus.const import DOMAIN
from custom_components.lidl_plus.diagnostics import async_get_config_entry_diagnostics
from custom_components.lidl_plus.statistics import spending_statistic_id

from .conftest import LIST_ID, FakeLidl, receipt

pytestmark = pytest.mark.freeze_time("2026-12-30 12:00:00+00:00")


def _id(hass: HomeAssistant, entry: MockConfigEntry, platform: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.unique_id}_{key}"
    )
    assert entity_id, key
    return entity_id


def _state(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> Any:
    return hass.states.get(_id(hass, entry, "sensor", key))


async def test_sensors(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    """The sensors show points, spending, coupons and rewards."""
    expected = {
        "points": "761",
        "last_receipt": "12.5",
        "last_receipt_saved": "2.0",
        "purchases_this_month": "2",
        "spending_today": "12.5",
        "spending_this_month": "42.5",
        "spending_this_year": "42.5",
        "available_coupons": "1",
        "active_coupons": "1",
        "offers": "1",
        "redeemable_rewards": "1",
        "expiring_points": "40",
        # The time on the receipt is the local time in the store.
        "last_purchase": "2026-12-30T08:15:00+00:00",
    }
    assert {key: _state(hass, loaded, key).state for key in expected} == expected
    attributes = _state(hass, loaded, "last_receipt").attributes
    assert attributes["unit_of_measurement"] == "EUR"
    assert attributes["store"] == "Teststadt"
    assert [item["name"] for item in attributes["items"]] == ["Milk", "Deposit"]
    assert attributes["items"][0]["discount"] == 0.5
    registry = er.async_get(hass)
    for key in ("card_number", "account_name", "upcoming_points"):
        assert registry.async_get(_id(hass, loaded, "sensor", key)).disabled


async def test_requests_like_the_app(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """Headers and history paging follow the app."""
    headers = lidl.of("GET", "/v4/promotionslist")[0][3]
    assert headers["Segment-Ids"] == "s1,s2"
    assert headers["Store-Id"] == "DE0001"
    assert headers["Accept-Language"] == "DE"
    assert headers["Zone"] == "DE1"
    details = lidl.of("GET", "/v5/DE/details")[0][3]
    assert details["storesIds"] == "DE0001"
    assert "Authorization" not in details
    headers = lidl.of("GET", "/v4/lists")[0][3]
    assert headers["Target-Audience"] == "43"
    assert headers["Store-Id"] == "DE0001"
    headers = lidl.of("PATCH", "/v5/lists/")[0][3]
    assert headers["Store-Id"] == "DE0001"
    assert headers["Content-Type"] == "application/json; charset=UTF-8"
    # Two empty years end the history: 2026, 2025, then nothing in 2024 and 2023.
    assert len(lidl.of("GET", "yearOffset")) == 4
    assert loaded.data["refresh_token"] == lidl.refresh_token != "refresh-1"
    # The public offers and stores never get the token.
    assert "Authorization" not in lidl.of("GET", "/offers")[0][3]


async def test_statistics(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """Old purchases are in the statistics at their own time, also late ones."""

    async def rows() -> list[dict]:
        await async_wait_recording_done(hass)
        statistic_id = spending_statistic_id(loaded)
        found = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            datetime(2020, 1, 1, tzinfo=UTC),
            None,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        return found[statistic_id]

    found = await rows()
    assert [row["sum"] for row in found] == [7.25, 37.25, 49.75]
    first = datetime(2025, 6, 1, 8, tzinfo=UTC)  # 10:00 in Berlin
    assert found[0]["start"] == first.timestamp()

    lidl.receipts[0].append(receipt("r4", "2026-12-10T10:00:00+00:00", 1.0))
    await loaded.runtime_data.purchases.async_refresh()
    assert [row["sum"] for row in await rows()] == [7.25, 37.25, 38.25, 50.75]


async def test_shopping_list_both_ways(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """Changes go to Lidl at once, and changes from the app arrive."""
    entity_id = _id(hass, loaded, "todo", f"shopping_list_{LIST_ID}")
    assert hass.states.get(entity_id).state == "1"

    async def call(action: str, **data: Any) -> None:
        await hass.services.async_call(
            "todo", action, {"entity_id": entity_id, **data}, blocking=True
        )

    await call("add_item", item="3 x Milk", description="fresh")
    added = lidl.items[1]
    assert (added["title"], added["quantity"], added["comment"]) == ("Milk", 3, "fresh")
    assert added["type"] == "FreeText"
    assert added["lastUpdate"] == "2026-12-30T12:00:00.000"

    await call("update_item", item="Butter", status="completed")
    butter = lidl.items[0]
    assert butter["isChecked"] is True
    assert butter["lastUpdate"] > "2026-12-29T10:00:00.000"

    await call("update_item", item="3 x Milk", rename="Milk", description="")
    assert lidl.items[1]["quantity"] == 1
    assert not lidl.items[1].get("comment")

    # Someone adds an item on a phone; the next write must not remove it.
    lidl.items.append({**butter, "id": "i9", "title": "Eggs", "isChecked": False})
    await call("remove_item", item="Butter")
    assert [item["title"] for item in lidl.items] == ["Milk", "Eggs"]
    assert hass.states.get(entity_id).state == "2"

    lidl.items[1]["title"] = "Brown eggs"
    await loaded.runtime_data.shopping_lists.async_refresh()
    answer = await hass.services.async_call(
        "todo",
        "get_items",
        {"entity_id": entity_id},
        blocking=True,
        return_response=True,
    )
    titles = [item["summary"] for item in answer[entity_id]["items"]]
    assert titles == ["Milk", "Brown eggs"]


async def test_catalog_product(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """A product chosen in the app stays one until it gets another name."""
    product = {
        "type": "ProductCatalog",
        "title": "Whole milk",
        "quantity": 1,
        "isChecked": False,
        "id": "i2",
        "brand": "Milbona",
        "productId": "p1",
        "images": {"thumbnail": {"url": "https://example.com/milk.png"}},
        "category": {"merchandiseFamilyId": "1"},
        "country": "DE",
        "lastUpdate": "2026-12-29T10:00:00.000",
        "productSource": "SHOPPINGLIST_SEARCH",
    }
    lidl.items.append({**product, "price": {"price": 1.05, "currency": "EUR"}})
    await loaded.runtime_data.shopping_lists.async_refresh()
    entity_id = _id(hass, loaded, "todo", f"shopping_list_{LIST_ID}")

    async def update(item: str, **data: Any) -> dict:
        await hass.services.async_call(
            "todo",
            "update_item",
            {"entity_id": entity_id, "item": item, **data},
            blocking=True,
        )
        sent = dict(lidl.of("PATCH", LIST_ID)[-1][2]["items"][0])
        assert sent.pop("lastUpdate") > product["lastUpdate"]
        return sent

    expected = {k: v for k, v in product.items() if k != "lastUpdate"}
    sent = await update("Whole milk", rename="3 x Whole milk", status="completed")
    assert sent == {**expected, "quantity": 3, "isChecked": True}

    assert await update("3 x Whole milk", rename="3 x Oat milk") == {
        "type": "FreeText",
        "title": "Oat milk",
        "quantity": 3,
        "isChecked": True,
        "id": "i2",
        "country": "DE",
        "productSource": "SHOPPINGLIST_SEARCH",
    }


async def test_search_and_add_product(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """A product can be searched with its price and put on the list."""

    async def search(query: str = "milk") -> list[dict]:
        answer = await hass.services.async_call(
            DOMAIN,
            "search_products",
            {"config_entry_id": loaded.entry_id, "query": query},
            blocking=True,
            return_response=True,
        )
        return answer["products"]

    milk, oat = await search(" milk ")
    assert "q=milk" in lidl.of("GET", "/search")[0][1]
    assert milk == {
        "id": "p1_DE",
        "title": "Whole milk",
        "brand": "Milbona",
        "packaging": "1 l",
        "price": 1.24,
        "currency": "EUR",
        "old_price": 1.39,
        "discount": "-10%",
        "deposit": 0.15,
        "price_without_deposit": 1.09,
        "lidl_plus_price": 0.99,
        "lidl_plus_discount": "-28%",
        "lidl_plus_start": "2026-12-28T00:00:00+01:00",
        "lidl_plus_end": "2027-01-02T23:59:59+01:00",
        "image": "https://example.com/m.png",
    }
    assert (oat["title"], oat["price"]) == ("Oat drink", None)

    entity_id = _id(hass, loaded, "todo", f"shopping_list_{LIST_ID}")

    async def add(product_id: str = milk["id"], **data: Any) -> dict:
        return await hass.services.async_call(
            DOMAIN,
            "add_product",
            {"entity_id": entity_id, "product_id": product_id, **data},
            blocking=True,
            return_response=True,
        )

    answer = await add()
    assert answer[entity_id] == {"title": "Whole milk", "brand": "Milbona"}
    assert "Authorization" not in lidl.of("GET", "/addtoinfo")[0][3]
    added = dict(lidl.items[1])
    assert added.pop("id")
    assert added.pop("lastUpdate")
    assert added == {
        "type": "ProductCatalog",
        "title": "Whole milk",
        "quantity": 1,
        "isChecked": False,
        "brand": "Milbona",
        "productId": "p1_DE",
        "images": lidl.products[0]["images"],
        "category": {"merchandiseFamilyId": "10"},
        "country": "DE",
        "productSource": "SHOPPINGLIST_SEARCH",
    }

    # Like in the app: once more raises the quantity and removes the tick.
    lidl.items[1]["isChecked"] = True
    await add(quantity=99)
    assert len(lidl.items) == 2
    assert (lidl.items[1]["quantity"], lidl.items[1]["isChecked"]) == (99, False)

    with pytest.raises(ServiceValidationError) as error:
        await add("unknown")
    assert error.value.translation_key == "unknown_product"
    for part, call in (("/addtoinfo", add), ("/search", search)):
        lidl.failures = {part: 500}
        with pytest.raises(HomeAssistantError) as failed:
            await call()
        assert failed.value.translation_key == "unexpected_answer"
    lidl.failures = {}
    lidl.odd_answers = {"/search": None}
    assert await search() == []


async def test_search_without_store(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry
) -> None:
    """Products belong to a store, so without one the user has to choose it."""
    lidl.failures = {"tickets.lidlplus.com": 404}
    assert await hass.config_entries.async_setup(entry.entry_id)
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            "search_products",
            {"config_entry_id": entry.entry_id, "query": "milk"},
            blocking=True,
            return_response=True,
        )
    assert error.value.translation_key == "no_store"
    assert "Store-Id" not in lidl.of("GET", "/v4/lists")[0][3]


async def test_move_item(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """Items can be sorted."""
    lidl.items.append({**lidl.items[0], "id": "i2", "title": "Eggs"})
    lists = loaded.runtime_data.shopping_lists
    await lists.async_move(LIST_ID, "i2", None)
    assert [item["id"] for item in lidl.items] == ["i2", "i1"]
    await lists.async_move(LIST_ID, "i2", "i1")
    assert [item["id"] for item in lidl.items] == ["i1", "i2"]


async def test_coupons(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """Only store coupons without a choice are activated."""
    button = _id(hass, loaded, "button", "activate_all_coupons")
    await hass.services.async_call(
        "button", "press", {"entity_id": button}, blocking=True
    )
    (request,) = lidl.of("POST", "/activation")
    assert "/v2/promotions/c1/" in request[1]
    assert request[2] == {"articleSelection": []}
    assert request[3]["Action-Location"] == "CouponList"

    await loaded.runtime_data.promotions.async_refresh()
    entity_id = _id(hass, loaded, "todo", "coupons")
    await hass.services.async_call(
        "todo",
        "update_item",
        {"entity_id": entity_id, "item": "c2", "status": "needs_action"},
        blocking=True,
    )
    assert "/v2/promotions/c2/" in lidl.of("DELETE", "/activation")[0][1]


@pytest.mark.parametrize("kind", ["Assignable", "AssignablePromotion", "Personalized"])
async def test_personal_coupons(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry, kind: str
) -> None:
    """Coupons that Lidl assigned to the user can be activated like in the app."""
    lidl.sections[0]["promotions"][0]["type"] = kind
    assert await hass.config_entries.async_setup(entry.entry_id)
    coupons = {c.id: c for c in entry.runtime_data.promotions.data.coupons}
    assert coupons["c1"].can_activate
    assert not coupons["c3"].can_activate


async def test_actions(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """The actions return receipts and offers."""

    async def call(action: str, **data: Any) -> dict:
        return await hass.services.async_call(
            DOMAIN,
            action,
            {"config_entry_id": loaded.entry_id, **data},
            blocking=True,
            return_response=True,
        )

    answer = await call("get_receipts", start_date="2026-12-01", end_date="2026-12-02")
    assert [r["id"] for r in answer["receipts"]] == ["r2"]
    assert answer["total"] == 30
    answer = await call("get_receipt", receipt_id="r2")
    assert answer["items"] == []
    assert answer["text"] == "Bread      1,99 A\nTotal & more"
    assert (await call("get_receipt", receipt_id="r3"))["points"] == 12
    assert (await call("get_offers"))["offers"][0]["price"] == 1.99
    with pytest.raises(ServiceValidationError):
        await call("get_receipt", receipt_id="unknown")
    with pytest.raises(ServiceValidationError):
        await call("get_receipts", start_date="2026-12-02", end_date="2026-12-01")


async def test_one_part_missing(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry
) -> None:
    """A country without points still gets the rest."""
    lidl.failures = {"mypoints.lidl.com": 404, "shopping-list": 500}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, entry, "points").state == "unknown"
    assert _state(hass, entry, "last_receipt").state == "12.5"


async def test_country_without_receipts(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry
) -> None:
    """Lidl has no digital receipts in every country."""
    lidl.failures = {"tickets.lidlplus.com": 404}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, entry, "points").state == "761"
    assert _state(hass, entry, "last_receipt").state == "unknown"
    # The history is still read once the receipts work.
    lidl.failures = {}
    await entry.runtime_data.purchases.async_refresh()
    assert len(entry.runtime_data.purchases.data.receipts) == 3


async def test_blocked(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """After a refusal nothing is sent for a while, and writing shows an error."""
    lidl.failures = {"lidl": 403}
    lists = loaded.runtime_data.shopping_lists
    with pytest.raises(HomeAssistantError):
        await lists.async_add(LIST_ID, "Milk", 1, None)
    await lists.async_refresh()
    assert not lists.last_update_success


async def test_unload_remove_diagnostics(
    hass: HomeAssistant, hass_storage: dict, loaded: MockConfigEntry
) -> None:
    """Diagnostics hold nothing personal, and removing deletes the receipts."""
    text = str(await async_get_config_entry_diagnostics(hass, loaded))
    for secret in ("refresh-", "Butter", "0012345678", "r3", loaded.unique_id):
        assert secret not in text
    key = f"lidl_plus.{loaded.entry_id}.receipts"
    assert key in hass_storage
    assert await hass.config_entries.async_unload(loaded.entry_id)
    assert loaded.state is ConfigEntryState.NOT_LOADED
    await hass.config_entries.async_remove(loaded.entry_id)
    assert key not in hass_storage


async def test_lidl_unreachable(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry
) -> None:
    """Without a connection the setup is tried again later."""
    lidl.failures = {"lidl": aiohttp.ClientError()}
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_unavailable_and_back(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """Entities are unavailable while Lidl can not be reached."""
    purchases = loaded.runtime_data.purchases
    lidl.failures = {"lidl": aiohttp.ClientError()}
    await purchases.async_refresh()
    assert _state(hass, loaded, "points").state == "unavailable"
    lidl.failures = {}
    await purchases.async_refresh()
    assert _state(hass, loaded, "points").state == "761"


async def test_rejected_access_token(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """A rejected access token is renewed once; one service can not end the sign-in."""
    purchases = loaded.runtime_data.purchases
    before = lidl.refresh_token
    lidl.rejected_once = {"/summary"}
    await purchases.async_refresh()
    assert purchases.last_update_success
    assert loaded.data["refresh_token"] == lidl.refresh_token != before

    lidl.failures = {"/summary": 401}
    await purchases.async_refresh()
    await hass.async_block_till_done()
    assert purchases.last_update_success
    assert purchases.data.points is None
    assert purchases.data.receipts
    assert not hass.config_entries.flow.async_progress()


@pytest.mark.parametrize(
    ("status", "body"),
    [(400, {"error": "invalid_request"}), (401, {}), (400, []), (400, b"<html>")],
)
async def test_token_server_problem(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry, status: int, body: Any
) -> None:
    """Only invalid_grant ends the sign-in; other problems are tried again."""
    lidl.token_error = (status, body)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.config_entries.flow.async_progress()

    lidl.token_error = None
    assert await hass.config_entries.async_reload(entry.entry_id)
    # The saved access token is used again after the next start.
    tokens = len(lidl.of("POST", "/connect/token"))
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert len(lidl.of("POST", "/connect/token")) == tokens


async def test_old_access_token(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry
) -> None:
    """An access token from before a long break is replaced."""
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, "access_token": "old", "access_token_expires": 1.0},
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert lidl.of("POST", "/connect/token")
    assert entry.data["access_token"] != "old"


async def test_odd_answers(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry
) -> None:
    """When Lidl changes some answers, the rest keeps working."""
    lidl.failures = {"segments": 500}
    lidl.odd_answers = {
        "/loyalty": {"new": "format"},
        "/userinfo": [],
        "/marketplace/": b"<html>",
        "/tickets?": {},
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, entry, "points").state == "761"
    assert _state(hass, entry, "available_coupons").state == "1"
    assert _state(hass, entry, "redeemable_rewards").state == "unknown"
    assert _state(hass, entry, "last_receipt").state == "unknown"
    assert _state(hass, entry, "last_purchase").state == "unknown"


async def test_new_day(
    hass: HomeAssistant, loaded: MockConfigEntry, freezer: Any
) -> None:
    """At midnight today's spending starts at zero without a request."""
    freezer.move_to("2026-12-30 23:00:00+00:00")
    async_fire_time_changed(hass, datetime(2026, 12, 30, 23, 0, 1, tzinfo=UTC))
    await hass.async_block_till_done()
    state = _state(hass, loaded, "spending_today")
    assert float(state.state) == 0
    reset = datetime.fromisoformat(state.attributes["last_reset"])
    assert reset == datetime(2026, 12, 30, 23, tzinfo=UTC)
    assert _state(hass, loaded, "spending_this_month").state == "42.5"


async def test_chosen_store(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry
) -> None:
    """The store from the options wins over the one of the last receipt."""
    hass.config_entries.async_update_entry(entry, options={"store": "DE0002"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert lidl.of("GET", "/v4/promotionslist")[0][3]["Store-Id"] == "DE0002"


async def test_store_without_zone(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry
) -> None:
    """The coupons also come when Lidl does not name the zone of the store."""
    lidl.failures = {"/v5/DE/details": 500}
    assert await hass.config_entries.async_setup(entry.entry_id)
    headers = lidl.of("GET", "/v4/promotionslist")[0][3]
    assert headers["Store-Id"] == "DE0001"
    assert "Zone" not in headers
    assert entry.runtime_data.promotions.data.coupons


async def test_lists_come_and_go(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """A list created in the app appears, a deleted one becomes unavailable."""
    lists = loaded.runtime_data.shopping_lists
    entity_id = _id(hass, loaded, "todo", f"shopping_list_{LIST_ID}")
    lidl.odd_answers = {"/api/v4/lists": {"lists": []}}
    await lists.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "unavailable"
    lidl.odd_answers = {}
    await lists.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "1"


async def test_shopping_list_errors(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """A change that did not reach Lidl shows an error."""
    lists = loaded.runtime_data.shopping_lists
    with pytest.raises(HomeAssistantError):  # deleted on a phone in the meantime
        await lists.async_update_item(LIST_ID, "gone", {"isChecked": True})
    await lists.async_delete(LIST_ID, ["gone"])
    assert [item["id"] for item in lidl.items] == ["i1"]
    for odd in ({}, {"items": {}}, {"items": [{"title": "no id"}]}):
        lidl.odd_answers = {"/api/v5/lists": odd}
        with pytest.raises(HomeAssistantError) as error:
            await lists.async_add(LIST_ID, "Milk", 1, None)
        assert error.value.translation_key == "unexpected_answer"


@pytest.mark.parametrize(
    ("failure", "key"),
    [
        (aiohttp.ClientError(), "cannot_connect"),
        (401, "unexpected_answer"),
        (429, "blocked"),
        (500, "unexpected_answer"),
    ],
)
async def test_coupon_errors(
    hass: HomeAssistant,
    lidl: FakeLidl,
    loaded: MockConfigEntry,
    failure: int | Exception,
    key: str,
) -> None:
    """A coupon that could not be activated shows why."""
    lidl.failures = {"/activation": failure}
    entity_id = _id(hass, loaded, "todo", "coupons")
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            "todo",
            "update_item",
            {"entity_id": entity_id, "item": "c1", "status": "completed"},
            blocking=True,
        )
    assert error.value.translation_key == key
    button = _id(hass, loaded, "button", "activate_all_coupons")
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            "button", "press", {"entity_id": button}, blocking=True
        )
    assert error.value.translation_key == key


async def test_wrong_use(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """Coupons can not be renamed, and a receipt can fail to load."""
    entity_id = _id(hass, loaded, "todo", "coupons")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "todo",
            "update_item",
            {"entity_id": entity_id, "item": "c1", "status": "needs_action"},
            blocking=True,
        )
    lidl.failures = {"/tickets/r2": 500}
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            DOMAIN,
            "get_receipt",
            {"config_entry_id": loaded.entry_id, "receipt_id": "r2"},
            blocking=True,
            return_response=True,
        )
    assert error.value.translation_key == "receipt_failed"
