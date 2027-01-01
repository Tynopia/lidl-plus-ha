"""Constants for the Lidl Plus integration."""

from datetime import timedelta
import logging
from typing import Final, NamedTuple

DOMAIN: Final = "lidl_plus"
LOGGER = logging.getLogger(__package__)

CONF_CALLBACK_URL: Final = "callback_url"
CONF_DEVICE_ID: Final = "device_id"
CONF_ACCESS_TOKEN: Final = "access_token"
CONF_ACCESS_TOKEN_EXPIRES: Final = "access_token_expires"
CONF_REFRESH_TOKEN: Final = "refresh_token"
CONF_SHOPPING_LIST_INTERVAL: Final = "shopping_list_interval"
CONF_STORE: Final = "store"

DEFAULT_SHOPPING_LIST_INTERVAL: Final = 5

PURCHASES_INTERVAL = timedelta(hours=1)
PROMOTIONS_INTERVAL = timedelta(hours=6)

# How long to leave Lidl alone after it refused a request (403/429).
BLOCKED_RETRY_AFTER: Final = 3600

DEFAULT_COUNTRY: Final = "DE"


class Country(NamedTuple):
    """A country of the app."""

    name: str
    currency: str
    languages: tuple[str, ...]  # the default one first


# From the public country configuration that the app loads when it starts
# (appgateway.lidlplus.com/configurationapp/v3/countries and /countryconfigurations).
# Lidl still lists the former currencies of Bulgaria and Croatia; both use the euro.
COUNTRIES: Final[dict[str, Country]] = {
    "AT": Country("Österreich", "EUR", ("de", "en")),
    "BE": Country("België", "EUR", ("fr", "nl", "en")),
    "BG": Country("България", "EUR", ("bg", "en")),
    "CH": Country("Schweiz", "CHF", ("de", "fr", "it")),
    "CS": Country("España | Canarias", "EUR", ("es", "en")),
    "CY": Country("Κύπρος", "EUR", ("el", "en", "de")),
    "CZ": Country("Česko", "CZK", ("cs", "en")),
    "DE": Country("Deutschland", "EUR", ("de", "en")),
    "DK": Country("Danmark", "DKK", ("da", "en")),
    "EE": Country("Eesti", "EUR", ("et", "ru", "en")),
    "ES": Country("España", "EUR", ("es", "en")),
    "FI": Country("Suomi", "EUR", ("fi", "en")),
    "FR": Country("France", "EUR", ("fr", "en")),
    "GB": Country("Great Britain", "GBP", ("en",)),
    "GR": Country("Ελλάδα", "EUR", ("el", "en", "de")),
    "HR": Country("Hrvatska", "EUR", ("hr", "de", "en")),
    "HU": Country("Magyarország", "HUF", ("hu", "en")),
    "IE": Country("Ireland", "EUR", ("en",)),
    "IT": Country("Italia", "EUR", ("it", "en")),
    "LT": Country("Lietuva", "EUR", ("lt", "en")),
    "LU": Country("Luxembourg", "EUR", ("fr", "en")),
    "LV": Country("Latvija", "EUR", ("lv", "ru", "en")),
    "MT": Country("Malta", "EUR", ("en",)),
    "NI": Country("Northern Ireland", "GBP", ("en",)),
    "NL": Country("Nederland", "EUR", ("nl", "en")),
    "PL": Country("Polska", "PLN", ("pl",)),
    "PT": Country("Portugal", "EUR", ("pt", "en")),
    "RO": Country("România", "RON", ("ro", "en")),
    "RS": Country("Srbija", "RSD", ("sr", "en")),
    "SE": Country("Sverige", "SEK", ("sv", "en")),
    "SI": Country("Slovenija", "EUR", ("sl", "en")),
    "SK": Country("Slovensko", "EUR", ("sk", "en")),
    "US": Country("United States", "USD", ("en",)),
}


def language_for(country: str, preferred: str) -> str:
    """Return the app language to use, honouring the Home Assistant language."""
    languages = COUNTRIES[country].languages
    short = preferred.split("-")[0].lower()
    return short if short in languages else languages[0]
