"""Config flow for the Lidl Plus integration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, override
import uuid

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_COUNTRY, CONF_LANGUAGE
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    LanguageSelector,
    LanguageSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)
import probatio

from .api import (
    LidlPlusAuthError,
    LidlPlusClient,
    LidlPlusConnectionError,
    LidlPlusError,
    LoginAttempt,
)
from .const import (
    CONF_CALLBACK_URL,
    CONF_DEVICE_ID,
    CONF_REFRESH_TOKEN,
    CONF_SHOPPING_LIST_INTERVAL,
    CONF_STORE,
    COUNTRIES,
    DEFAULT_COUNTRY,
    DEFAULT_SHOPPING_LIST_INTERVAL,
    DOMAIN,
    LOGGER,
    language_for,
)
from .coordinator import FORMAT_ERRORS, LidlPlusConfigEntry


class LidlPlusConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the sign-in to Lidl Plus."""

    VERSION = 1

    _country: str
    _language: str
    _attempt: LoginAttempt | None = None

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: LidlPlusConfigEntry,
    ) -> LidlPlusOptionsFlow:
        """Return the options flow."""
        return LidlPlusOptionsFlow()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the country of the account."""
        if user_input is not None:
            self._country = user_input[CONF_COUNTRY]
            self._language = language_for(self._country, self.hass.config.language)
            if len(COUNTRIES[self._country].languages) > 1:
                return await self.async_step_language()
            return await self.async_step_login()

        home = self.hass.config.country
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_COUNTRY,
                        default=home if home in COUNTRIES else DEFAULT_COUNTRY,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=code, label=country.name)
                                for code, country in COUNTRIES.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                            sort=True,
                        )
                    )
                }
            ),
        )

    async def async_step_language(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the language if Lidl offers several in the country."""
        if user_input is not None:
            self._language = user_input[CONF_LANGUAGE]
            return await self.async_step_login()

        return self.async_show_form(
            step_id="language",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_LANGUAGE, default=self._language
                    ): LanguageSelector(
                        LanguageSelectorConfig(
                            languages=list(COUNTRIES[self._country].languages),
                            native_name=True,
                        )
                    )
                }
            ),
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Sign in again after Lidl ended the session."""
        self._country = entry_data[CONF_COUNTRY]
        self._language = entry_data[CONF_LANGUAGE]
        return await self.async_step_login()

    async def async_step_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the address to sign in, and take the address Lidl answers with."""
        if self._attempt is None:
            self._attempt = LoginAttempt(self._country, self._language)
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                code = self._attempt.parse_callback(user_input[CONF_CALLBACK_URL])
            except ValueError:
                errors["base"] = "invalid_callback"
            else:
                if result := await self._async_finish(self._attempt, code, errors):
                    return result
                self._attempt = LoginAttempt(self._country, self._language)

        return self.async_show_form(
            step_id="login",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_CALLBACK_URL): TextSelector()}
            ),
            description_placeholders={
                "login_url": self._attempt.url,
                "callback": "com.lidlplus.app://callback",
            },
            errors=errors,
        )

    async def _async_finish(
        self, attempt: LoginAttempt, code: str, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Trade the code for tokens; a code only works once."""
        reauth = self._get_reauth_entry() if self.source == SOURCE_REAUTH else None
        device_id = reauth.data[CONF_DEVICE_ID] if reauth else str(uuid.uuid4())
        client = LidlPlusClient(
            async_get_clientsession(self.hass),
            self._country,
            self._language,
            device_id,
        )
        try:
            await client.async_login(attempt, code)
        except LidlPlusConnectionError:
            errors["base"] = "cannot_connect"
            return None
        except LidlPlusAuthError:
            errors["base"] = "invalid_auth"
            return None
        except (LidlPlusError, *FORMAT_ERRORS):
            LOGGER.exception("Unexpected answer to the sign-in")
            errors["base"] = "unknown"
            return None
        if not client.account_id:
            LOGGER.error("Lidl did not say which account signed in")
            errors["base"] = "unknown"
            return None

        await self.async_set_unique_id(client.account_id)
        if reauth:
            self._abort_if_unique_id_mismatch()
            return self.async_update_reload_and_abort(
                reauth, data_updates={CONF_REFRESH_TOKEN: client.refresh_token}
            )
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title="Lidl Plus",
            data={
                CONF_COUNTRY: self._country,
                CONF_LANGUAGE: self._language,
                CONF_DEVICE_ID: device_id,
                CONF_REFRESH_TOKEN: client.refresh_token,
            },
        )


class LidlPlusOptionsFlow(OptionsFlowWithReload):
    """Choose the store and how often the shopping lists are read."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options."""
        if user_input is not None:
            user_input[CONF_SHOPPING_LIST_INTERVAL] = int(
                user_input[CONF_SHOPPING_LIST_INTERVAL]
            )
            return self.async_create_entry(data=user_input)

        entry: LidlPlusConfigEntry = self.config_entry
        client = LidlPlusClient(
            async_get_clientsession(self.hass),
            entry.data[CONF_COUNTRY],
            entry.data[CONF_LANGUAGE],
            entry.data[CONF_DEVICE_ID],
        )
        try:
            stores = await client.async_get_stores()
        except (LidlPlusError, *FORMAT_ERRORS):
            return self.async_abort(reason="cannot_connect")

        schema = probatio.Schema(
            {
                probatio.Optional(CONF_STORE): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=store.key, label=store.label)
                            for store in sorted(stores, key=lambda s: s.label)
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                probatio.Required(
                    CONF_SHOPPING_LIST_INTERVAL, default=DEFAULT_SHOPPING_LIST_INTERVAL
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=60,
                        step=1,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, entry.options),
        )
