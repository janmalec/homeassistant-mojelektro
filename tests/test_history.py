"""Tests for range fetching, hourly statistics, backfill and yearly sensors."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.mojelektro.history import (
    build_statistics,
    hourly_totals,
    statistic_id,
)
from custom_components.mojelektro.moj_elektro_api import MojElektroApi

from .fake_api import TZ, FakeMojElektro, FakeSession, quarter_value, quarters

METER = "7-112636"
YEAR_START = date(2026, 1, 1)
NOW = datetime(2026, 12, 13, 10, 0, tzinfo=TZ)
PUBLISHED = date(2026, 12, 13)  # 15 min data up to 13 Dec 00:00


def expected_total(tag, day_from, day_to):
    return sum(quarter_value(tag, e) for e in quarters(day_from, day_to))


async def test_get_readings_splits_long_ranges():
    server = FakeMojElektro(YEAR_START, PUBLISHED)
    api = MojElektroApi("token", METER, None, FakeSession(server))
    data = await api.get_readings(date(2026, 1, 1), date(2026, 4, 1), ["A+", "A-"])
    assert data is not None
    stamps = [ts for ts, _ in data["A+"]]
    # every quarter from 1 Jan 00:15 to 1 Apr 00:00, no gaps or duplicates,
    # including the DST day (29 March, 92 quarters)
    assert stamps == list(quarters(date(2026, 1, 1), date(2026, 4, 1)))
    assert all("startTime" in c for c in server.calls)
    assert len(server.calls) == 3  # 90 days = 3 x 30


async def test_get_readings_registers_inclusive():
    server = FakeMojElektro(YEAR_START, PUBLISHED)
    api = MojElektroApi("token", METER, None, FakeSession(server))
    data = await api.get_readings(YEAR_START, YEAR_START, ["A+_T0", "A-_T0"])
    assert [v for _, v in data["A+_T0"]] == [12000.0]
    assert [v for _, v in data["A-_T0"]] == [5000.0]


async def test_get_readings_failure_returns_none():
    class Broken(FakeMojElektro):
        def handle(self, url):
            return 500, {}

    api = MojElektroApi("token", METER, None, FakeSession(Broken(YEAR_START, PUBLISHED)))
    assert await api.get_readings(YEAR_START, date(2026, 2, 1), ["A+"]) is None


async def test_rate_limit_is_retried():
    server = FakeMojElektro(YEAR_START, PUBLISHED)
    server.fail_next = [429, 429]
    api = MojElektroApi("token", METER, None, FakeSession(server))
    data = await api.get_readings(date(2026, 2, 1), date(2026, 2, 2), ["A+"])
    assert data is not None and len(data["A+"]) == 96


async def test_partial_returns_what_was_fetched():
    server = FakeMojElektro(YEAR_START, PUBLISHED)
    server.limit_after = 2
    api = MojElektroApi("token", METER, None, FakeSession(server))
    assert await api.get_readings(date(2026, 1, 1), date(2026, 4, 1), ["A+"]) is None
    server.calls.clear()
    data = await api.get_readings(date(2026, 1, 1), date(2026, 4, 1), ["A+"], partial=True)
    # two chunks of 30 days arrived, the third was refused
    assert [ts for ts, _ in data["A+"]] == list(quarters(date(2026, 1, 1), date(2026, 3, 2)))


def test_hourly_totals_dst_and_tail():
    readings = [(e, quarter_value("A+", e)) for e in quarters(date(2026, 3, 28), date(2026, 3, 31))]
    readings = readings[:-2]  # last hour incomplete: not published yet
    hours = hourly_totals(readings)
    starts = [h for h, _ in hours]
    assert starts[0] == datetime(2026, 3, 27, 23, tzinfo=timezone.utc)
    assert all(b - a == timedelta(hours=1) for a, b in zip(starts, starts[1:]))
    # 28th has 24 hours, 29th (DST) 23, 30th 24, minus the incomplete last one
    assert len(hours) == 24 + 23 + 24 - 1
    assert sum(v for _, v in hours) == pytest.approx(sum(v for _, v in readings[:-2]))


def test_hourly_totals_hole_inside_does_not_block():
    readings = [(e, 1.0) for e in quarters(date(2026, 5, 1), date(2026, 5, 2))]
    del readings[40]  # one missing quarter in the middle
    hours = hourly_totals(readings)
    assert len(hours) == 24
    assert sum(v for _, v in hours) == pytest.approx(95.0)


def test_build_statistics_continues_sum():
    h0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    stats = build_statistics([(h0, 1.0), (h0 + timedelta(hours=1), 2.5)], 10.0)
    assert [s["sum"] for s in stats] == [11.0, 13.5]


def stats_sum(hass, stat_id, start, end):
    rows = statistics_during_period(hass, start, end, {stat_id}, "hour", None, {"sum", "state"})
    return rows.get(stat_id, [])


@pytest.fixture
async def setup(recorder_mock, hass: HomeAssistant, enable_custom_integrations, freezer):
    await hass.config.async_set_time_zone("Europe/Ljubljana")
    freezer.move_to(NOW)
    server = FakeMojElektro(YEAR_START, PUBLISHED)
    entry = MockConfigEntry(domain="mojelektro", data={"token": "t", "meter_id": METER})
    entry.add_to_hass(hass)
    with patch(
        "custom_components.mojelektro.sensor.async_get_clientsession",
        return_value=FakeSession(server),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return hass, server, entry


async def run_importer(hass, freezer, seconds):
    """Move the clock forward in steps, so interval timers fire as in real life."""
    step = 1800
    while seconds > 0:
        freezer.tick(timedelta(seconds=min(step, seconds)))
        seconds -= step
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


async def test_backfill_and_incremental(setup, freezer):
    hass, server, _entry = setup
    await run_importer(hass, freezer, 61)

    sid_in = statistic_id(METER, "energy_input")
    sid_out = statistic_id(METER, "energy_output")
    assert sid_in == "mojelektro:7_112636_energy_input"
    year = dt_util.as_utc(datetime(2026, 1, 1, tzinfo=TZ))

    rows = await hass.async_add_executor_job(stats_sum, hass, sid_in, year, None)
    # one row per hour from 1 Jan 00:00 local to 12 Dec 23:00 local
    expected_hours = int((datetime(2026, 12, 13, tzinfo=TZ) - datetime(2026, 1, 1, tzinfo=TZ)).total_seconds() // 3600)
    assert len(rows) == expected_hours
    assert rows[-1]["sum"] == pytest.approx(expected_total("A+", YEAR_START, PUBLISHED), abs=0.01)
    rows_out = await hass.async_add_executor_job(stats_sum, hass, sid_out, year, None)
    assert rows_out[-1]["sum"] == pytest.approx(expected_total("A-", YEAR_START, PUBLISHED), abs=0.01)
    calls_after_backfill = len(server.calls)

    # Next day: one more day is published; the 48 h window is re-imported
    server.published_until = date(2026, 12, 14)
    await run_importer(hass, freezer, 24 * 3600)
    rows = await hass.async_add_executor_job(stats_sum, hass, sid_in, year, None)
    assert len(rows) == expected_hours + 24
    assert rows[-1]["sum"] == pytest.approx(expected_total("A+", YEAR_START, date(2026, 12, 14)), abs=0.01)
    # sums stay continuous: each hour's sum minus the previous equals its state
    diffs = [b["sum"] - a["sum"] - b["state"] for a, b in zip(rows, rows[1:])]
    assert max(abs(d) for d in diffs) < 1e-6
    # the incremental runs only needed small requests
    assert len(server.calls) - calls_after_backfill < 40


async def test_backfill_resumes_after_rate_limit(setup, freezer):
    hass, server, _entry = setup
    server.limit_after = len([c for c in server.calls if "meter-readings" in c]) + 4
    await run_importer(hass, freezer, 61)
    sid_in = statistic_id(METER, "energy_input")
    year = dt_util.as_utc(datetime(2026, 1, 1, tzinfo=TZ))
    rows = await hass.async_add_executor_job(stats_sum, hass, sid_in, year, None)
    assert 0 < len(rows) < 8000  # part of the year, saved
    server.limit_after = None
    await run_importer(hass, freezer, 2 * 3600)
    rows = await hass.async_add_executor_job(stats_sum, hass, sid_in, year, None)
    assert rows[-1]["sum"] == pytest.approx(expected_total("A+", YEAR_START, PUBLISHED), abs=0.01)
    diffs = [b["sum"] - a["sum"] - b["state"] for a, b in zip(rows, rows[1:])]
    assert max(abs(d) for d in diffs) < 1e-6


async def test_yearly_sensors(setup):
    hass, server, _entry = setup
    st = hass.states.get("sensor.moj_elektro_yearly_input")
    assert st is not None
    exp_in = server.register("A+_T0", PUBLISHED) - server.register("A+_T0", YEAR_START)
    exp_out = server.register("A-_T0", PUBLISHED) - server.register("A-_T0", YEAR_START)
    assert float(st.state) == pytest.approx(exp_in, abs=0.001)
    assert float(hass.states.get("sensor.moj_elektro_yearly_output").state) == pytest.approx(exp_out, abs=0.001)
    assert float(hass.states.get("sensor.moj_elektro_yearly_balance").state) == pytest.approx(exp_out - exp_in, abs=0.002)
    assert st.attributes["data_until"].startswith("2026-12-13T00:00:00")
    assert st.attributes["year"] == 2026
    # daily/monthly diff sensors no longer create (wrong) statistics
    assert "state_class" not in hass.states.get("sensor.moj_elektro_daily_input").attributes
    assert "state_class" not in st.attributes
