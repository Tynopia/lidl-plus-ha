"""Long-term statistics of the spending, built from the digital receipts."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import hashlib
from typing import TYPE_CHECKING

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.const import CONF_COUNTRY
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .models import Receipt

if TYPE_CHECKING:
    from .coordinator import LidlPlusConfigEntry


def spending_statistic_id(entry: LidlPlusConfigEntry) -> str:
    """Return a statistic id that stays the same when the account is added again."""
    account = hashlib.sha256((entry.unique_id or entry.entry_id).encode()).hexdigest()
    return f"{DOMAIN}:spending_{entry.data[CONF_COUNTRY].lower()}_{account[:8]}"


@callback
def async_import_spending(
    hass: HomeAssistant,
    entry: LidlPlusConfigEntry,
    receipts: list[Receipt],
    currency: str,
) -> None:
    """Write the spending per hour, at the time of purchase.

    A sensor only knows the moment Home Assistant saw a receipt. These statistics also
    cover purchases from before the integration was installed. The whole series is
    written every time, because a late receipt changes every later sum.
    """
    if not receipts:
        return
    timezone = dt_util.get_default_time_zone()
    per_hour: defaultdict[datetime, float] = defaultdict(float)
    for receipt in receipts:
        moment = dt_util.as_utc(receipt.local_date(timezone))
        per_hour[moment.replace(minute=0, second=0, microsecond=0)] += receipt.total

    total = 0.0
    statistics: list[StatisticData] = []
    for start, amount in sorted(per_hour.items()):
        total += amount
        statistics.append(
            StatisticData(start=start, state=round(amount, 2), sum=round(total, 2))
        )
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{entry.title} spending",
            source=DOMAIN,
            statistic_id=spending_statistic_id(entry),
            unit_class=None,
            unit_of_measurement=currency,
        ),
        statistics,
    )
