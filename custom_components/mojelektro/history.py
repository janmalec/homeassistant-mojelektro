"""Hourly long-term statistics for Moj Elektro, with backfill.

The API publishes 15 minute meter data with a delay of about a day, so the
values cannot be recorded by normal sensors at the right time. Instead, this
module writes them as external statistics with the correct timestamps:

    mojelektro:<meter>_energy_input   (A+, energy taken from the grid)
    mojelektro:<meter>_energy_output  (A-, energy delivered to the grid)

On the first run it backfills from 1 January of the current year. Every run
after that re-imports the last REIMPORT_HOURS hours too, so later corrections
by the distributor (preliminary data) are picked up. The sums stay continuous
because each run continues from the stored sum just before the window.
These statistics can be used in the Energy dashboard and statistics cards.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import DOMAIN

try:  # HA 2025.4+
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # pragma: no cover - older Home Assistant
    StatisticMeanType = None

try:  # HA 2025.10+
    from homeassistant.util.unit_conversion import EnergyConverter

    ENERGY_UNIT_CLASS = EnergyConverter.UNIT_CLASS
except (ImportError, AttributeError):  # pragma: no cover
    ENERGY_UNIT_CLASS = None

_LOGGER = logging.getLogger(__name__)

REIMPORT_HOURS = 48
QUARTERS_PER_HOUR = 4
QUARTER = timedelta(minutes=15)
HOUR = timedelta(hours=1)

SERIES = {
    # API tag: (statistic suffix, name)
    "A+": ("energy_input", "Moj Elektro prejeta energija"),
    "A-": ("energy_output", "Moj Elektro oddana energija"),
}


def statistic_id(meter_id: str, suffix: str) -> str:
    """Statistic id for a meter, e.g. mojelektro:7_112636_energy_input."""
    return f"{DOMAIN}:{slugify(meter_id)}_{suffix}"


def hourly_totals(readings: list[tuple[datetime, float]]) -> list[tuple[datetime, float]]:
    """Sum 15 minute readings (end-of-interval timestamps) into UTC hours.

    The list runs without gaps from the first hour to the last COMPLETE hour.
    Anything after that is not published yet and is left for a later run.
    A hole inside the data (rare, a missing reading at the distributor) is
    counted with what is there, so it can't block the import forever.
    """
    buckets: dict[datetime, list[float]] = defaultdict(list)
    for end, value in readings:
        start = end.astimezone(timezone.utc) - QUARTER  # UTC first: no wall-clock maths
        buckets[start.replace(minute=0, second=0, microsecond=0)].append(value)
    complete = [h for h, values in buckets.items() if len(values) == QUARTERS_PER_HOUR]
    if not complete:
        return []
    last = max(complete)
    hours = []
    hour = min(buckets)
    while hour <= last:
        values = buckets.get(hour, [])
        if len(values) != QUARTERS_PER_HOUR:
            _LOGGER.warning("Moj Elektro data for %s has %s of 4 quarters", hour, len(values))
        hours.append((hour, sum(values)))
        hour += HOUR
    return hours


def build_statistics(
    hours: list[tuple[datetime, float]], start_sum: float
) -> list[StatisticData]:
    """Running sums for hourly totals, continuing from start_sum."""
    stats = []
    total = start_sum
    for hour, value in hours:
        total += value
        stats.append(StatisticData(start=hour, state=round(value, 4), sum=round(total, 4)))
    return stats


def metadata(meter_id: str, suffix: str, name: str) -> StatisticMetaData:
    """Statistics metadata, compatible with older and newer Home Assistant."""
    meta = {
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": statistic_id(meter_id, suffix),
        "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
    }
    if StatisticMeanType is not None:
        meta["mean_type"] = StatisticMeanType.NONE
    else:  # pragma: no cover
        meta["has_mean"] = False
    if ENERGY_UNIT_CLASS is not None:
        meta["unit_class"] = ENERGY_UNIT_CLASS
    return meta


class StatisticsImporter:
    """Keeps the hourly statistics up to date."""

    def __init__(self, hass: HomeAssistant, api, meter_id: str) -> None:
        self.hass = hass
        self.api = api
        self.meter_id = meter_id
        self._lock = asyncio.Lock()

    async def _last_stat(self, stat_id: str) -> tuple[datetime, float] | None:
        """(start, sum) of the newest stored hour, or None."""
        last = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, stat_id, True, {"sum"}
        )
        rows = last.get(stat_id)
        if not rows:
            return None
        return dt_util.utc_from_timestamp(rows[0]["start"]), rows[0]["sum"] or 0.0

    async def _sum_before(self, stat_id: str, hour: datetime) -> float | None:
        """Stored sum of the hour just before `hour`, or None."""
        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            hour - HOUR,
            hour,
            {stat_id},
            "hour",
            None,
            {"sum"},
        )
        found = rows.get(stat_id)
        if not found:
            return None
        return found[-1]["sum"]

    async def _window(self, stat_id: str) -> tuple[datetime, float]:
        """Where to start importing and the sum to continue from."""
        last = await self._last_stat(stat_id)
        if last is None:
            first_day = dt_util.start_of_local_day(date(dt_util.now().year, 1, 1))
            return dt_util.as_utc(first_day), 0.0
        last_start, last_sum = last
        start = last_start - timedelta(hours=REIMPORT_HOURS - 1)
        base = await self._sum_before(stat_id, start)
        if base is None:
            # Not enough history for a re-import window: just continue.
            return last_start + HOUR, last_sum
        return start, base

    async def async_update(self, *_) -> None:
        """Fetch new data and write it to the statistics."""
        if self._lock.locked():
            return
        async with self._lock:
            try:
                await self._update()
            except Exception:  # noqa: BLE001 - never break the integration
                _LOGGER.exception("Updating Moj Elektro statistics failed")

    async def _update(self) -> None:
        windows = {}
        for tag, (suffix, _name) in SERIES.items():
            windows[tag] = await self._window(statistic_id(self.meter_id, suffix))

        earliest = min(start for start, _ in windows.values())
        today = dt_util.now().date()
        first_day = dt_util.as_local(earliest).date()
        if first_day > today:
            return

        readings = await self.api.get_readings(first_day, today, list(SERIES), partial=True)
        if readings is None:
            _LOGGER.warning("Could not fetch 15 minute data from Moj Elektro; will retry later.")
            return

        for tag, (suffix, name) in SERIES.items():
            start, base = windows[tag]
            hours = [(h, v) for h, v in hourly_totals(readings[tag]) if h >= start]
            # The window must start exactly where the stored sums end.
            if not hours or hours[0][0] != start:
                _LOGGER.debug("No new complete hours for %s from %s", tag, start)
                continue
            stats = build_statistics(hours, base)
            async_add_external_statistics(
                self.hass, metadata(self.meter_id, suffix, name), stats
            )
            _LOGGER.info(
                "Moj Elektro statistics %s: wrote %s hours (%s to %s)",
                tag, len(stats), stats[0]["start"], stats[-1]["start"],
            )
