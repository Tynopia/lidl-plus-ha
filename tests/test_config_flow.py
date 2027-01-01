"""Tests for signing in and the options."""

import base64
import hashlib
from typing import Any

import aiohttp
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
import pytest
from pytest_homeassistant.common import MockConfigEntry
from yarl import URL

from custom_components.lidl_plus.const import DOMAIN

from .conftest import ACCOUNT, FakeLidl, callback_url


async def _open_login(hass: HomeAssistant) -> dict:
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["step_id"] == "user"
    result = await flow.async_configure(result["flow_id"], {"country": "DE"})
    assert result["step_id"] == "language"
    result = await flow.async_configure(result["flow_id"], {"language": "de"})
    assert result["step_id"] == "login"
    return result


async def test_language(hass: HomeAssistant, lidl: FakeLidl) -> None:
    """The chosen language is used for the sign-in page and is stored."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"country": "CH"})
    assert result["step_id"] == "language"
    assert result["data_schema"]({}) == {"language": "de"}
    with pytest.raises(InvalidData):
        await flow.async_configure(result["flow_id"], {"language": "en"})

    result = await flow.async_configure(result["flow_id"], {"language": "fr"})
    login = result["description_placeholders"]["login_url"]
    assert URL(login).query["language"] == "FR-CH"
    result = await flow.async_configure(
        result["flow_id"], {"callback_url": callback_url(login)}
    )
    await hass.async_block_till_done()
    assert result["data"]["language"] == "fr"


async def test_single_language(hass: HomeAssistant, lidl: FakeLidl) -> None:
    """The language is not asked if there is only one."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"country": "PL"})
    assert result["step_id"] == "login"
    login = URL(result["description_placeholders"]["login_url"])
    assert login.query["language"] == "PL-PL"


async def test_sign_in(hass: HomeAssistant, lidl: FakeLidl) -> None:
    """The sign-in sends what the app sends and stores no password or code."""
    result = await _open_login(hass)
    login = URL(result["description_placeholders"]["login_url"])
    assert login.origin() == URL("https://accounts.lidl.com")
    query = login.query
    assert query["client_id"] == "LidlPlusNativeClient"
    assert query["redirect_uri"] == "com.lidlplus.app://callback"
    assert query["scope"] == "openid profile offline_access lpprofile lpapis"
    assert query["code_challenge_method"] == "S256"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"callback_url": f"  {callback_url(str(login))}\n"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == ACCOUNT
    assert set(result["data"]) == {
        "country",
        "language",
        "device_id",
        "refresh_token",
        "access_token",
        "access_token_expires",
    }
    # Like the app, the first setup uses the token of the sign-in.
    assert len(lidl.of("POST", "/connect/token")) == 1
    assert result["result"].state is ConfigEntryState.LOADED

    body, headers = lidl.of("POST", "/connect/token")[0][2:]
    assert set(body) == {"grant_type", "code", "redirect_uri", "code_verifier"}
    digest = hashlib.sha256(body["code_verifier"].encode()).digest()
    assert query["code_challenge"] == base64.urlsafe_b64encode(digest).decode()[:-1]
    assert headers["Authorization"].startswith("Basic ")


async def test_sign_in_errors(hass: HomeAssistant, lidl: FakeLidl) -> None:
    """A wrong address keeps the link; a used code gives a new one."""
    result = await _open_login(hass)
    flow = hass.config_entries.flow
    login = result["description_placeholders"]["login_url"]

    for text in (
        "nonsense",
        "com.lidlplus.app://callback?code=a&state=other",
        "https://accounts.lidl.com/connect/authorize/callback?client_id=LidlPlusNative"
        "Client&redirect_uri=com.lidlplus.app%3A%2F%2Fcallback&state=x",
    ):
        result = await flow.async_configure(result["flow_id"], {"callback_url": text})
        assert result["errors"] == {"base": "invalid_callback"}
        assert result["description_placeholders"]["login_url"] == login

    result = await flow.async_configure(
        result["flow_id"], {"callback_url": callback_url(login, "used")}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    login = result["description_placeholders"]["login_url"]

    result = await flow.async_configure(
        result["flow_id"], {"callback_url": callback_url(login)}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("failures", "odd_answers", "error"),
    [
        ({"/connect/token": aiohttp.ClientError()}, {}, "cannot_connect"),
        ({"/connect/token": 500}, {}, "unknown"),
        ({}, {"/connect/token": {"error": "?"}}, "unknown"),
        ({}, {"/connect/token": {"access_token": "a"}}, "unknown"),
        (
            {},
            {"/connect/token": {"access_token": "a", "refresh_token": "b"}},
            "unknown",
        ),
        (
            {},
            {"/connect/token": {"access_token": "a.!.c", "refresh_token": "b"}},
            "unknown",
        ),
    ],
)
async def test_sign_in_recovers(
    hass: HomeAssistant,
    lidl: FakeLidl,
    failures: dict[str, Any],
    odd_answers: dict[str, Any],
    error: str,
) -> None:
    """After a problem at Lidl the same dialog can still be finished."""
    result = await _open_login(hass)
    flow = hass.config_entries.flow
    lidl.failures, lidl.odd_answers = failures, odd_answers
    login = result["description_placeholders"]["login_url"]
    result = await flow.async_configure(
        result["flow_id"], {"callback_url": callback_url(login)}
    )
    assert result["errors"] == {"base": error}

    lidl.failures, lidl.odd_answers = {}, {}
    login = result["description_placeholders"]["login_url"]
    result = await flow.async_configure(
        result["flow_id"], {"callback_url": callback_url(login)}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == ACCOUNT
    await hass.async_block_till_done()


async def test_account_only_once(
    hass: HomeAssistant, lidl: FakeLidl, entry: MockConfigEntry
) -> None:
    """The same account can not be added twice."""
    result = await _open_login(hass)
    login = result["description_placeholders"]["login_url"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"callback_url": callback_url(login)}
    )
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("subject", "reason"),
    [(ACCOUNT, "reauth_successful"), ("someone-else", "unique_id_mismatch")],
)
async def test_expired_sign_in(
    hass: HomeAssistant,
    lidl: FakeLidl,
    entry: MockConfigEntry,
    subject: str,
    reason: str,
) -> None:
    """An expired session asks to sign in again, with the same account."""
    lidl.refresh_token = "refresh-9"
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == "reauth"

    lidl.subject = subject
    result = await hass.config_entries.flow.async_configure(flow["flow_id"])
    login = result["description_placeholders"]["login_url"]
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"callback_url": callback_url(login)}
    )
    await hass.async_block_till_done()
    assert result["reason"] == reason
    assert entry.data["device_id"].endswith("2a")


async def test_options(
    hass: HomeAssistant, lidl: FakeLidl, loaded: MockConfigEntry
) -> None:
    """The chosen store and interval are used after a reload."""
    lidl.failures = {"stores.lidlplus.com": 500}
    result = await hass.config_entries.options.async_init(loaded.entry_id)
    assert result["reason"] == "cannot_connect"

    lidl.failures = {}
    result = await hass.config_entries.options.async_init(loaded.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"store": "DE0001", "shopping_list_interval": 10}
    )
    await hass.async_block_till_done()
    assert loaded.options == {"store": "DE0001", "shopping_list_interval": 10}
    interval = loaded.runtime_data.shopping_lists.update_interval
    assert interval.total_seconds() == 600
