"""Tests for the first import."""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant import config_entries
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.smarthub.api import Aggregation, SmartHubLocation
from custom_components.smarthub.const import DOMAIN, ELECTRIC_SERVICE, GAS_INDUSTRY
from custom_components.smarthub.sensor import SmartHubDataUpdateCoordinator

ZONE = ZoneInfo("America/Chicago")
NOW = "2026-04-10T15:30:00+00:00"  # 10:30 in Chicago
LOCATION = SmartHubLocation(id="11111", service=ELECTRIC_SERVICE, description="home", provider="Coop", has_gas=True)
FORM = {
    "email": "a@example.com", "password": "x", "account_id": "123456",
    "host": "test.smarthub.coop", "timezone": "America/Chicago", "poll_interval": 360,
}


class FakeAPI:
    """Returns 1 ft³ for every hour or day, including one reading at the end of each period."""

    timezone = "America/Chicago"

    def __init__(self):
        """Start without requests or periods that stay pending."""
        self.requests = []
        self.pending = set()

    async def get_energy_data(self, location, aggregation, start_datetime=None, industry="ELECTRIC", end_datetime=None):
        """Answer like SmartHub, with a partial reading where the next period starts."""
        self.requests.append((aggregation, start_datetime, end_datetime))
        if start_datetime.date().isoformat() in self.pending:
            return None
        end = end_datetime or datetime.now(ZONE)
        step = timedelta(hours=1) if aggregation == Aggregation.HOURLY else timedelta(days=1)
        usage, time = [], start_datetime.astimezone(ZONE)
        while time < end:
            usage.append({"reading_time": time, "consumption": 1})
            time += step
        usage.append({"reading_time": time, "consumption": 0.25})
        return {"USAGE": usage, "meter_name": "1", "unit_of_measure": "FT3"}


def make_coordinator(hass, api, **data):
    """Create a coordinator with entry data."""
    entry = MockConfigEntry(domain=DOMAIN, data={"account_id": "123456", **data}, unique_id="x")
    return SmartHubDataUpdateCoordinator(hass, api, timedelta(hours=6), entry)


@pytest.mark.parametrize(
    ("data", "first"), [({}, "2026-01-10"), ({"history_start": "2025-10-15"}, "2025-10-15")]
)
async def test_history_is_requested_in_periods(hass, freezer, data, first):
    """Periods follow each other from local midnight and never exceed 30 days."""
    freezer.move_to(NOW)
    api = FakeAPI()
    history = await make_coordinator(hass, api, **data)._fetch_history(LOCATION, Aggregation.HOURLY, GAS_INDUSTRY)

    periods = [(start, end) for _, start, end in api.requests]
    assert periods[0][0] == datetime.fromisoformat(first).replace(tzinfo=ZONE)
    assert periods[-1][1] == datetime(2026, 4, 10, 10, tzinfo=ZONE)
    assert all(a[1] == b[0] for a, b in zip(periods, periods[1:]))
    assert all(start.hour == 0 and end - start <= timedelta(days=30) for start, end in periods)
    times = [reading["reading_time"] for reading in history["USAGE"]]
    assert times == sorted(set(times))
    # Only the very last reading may be a partial one
    assert {reading["consumption"] for reading in history["USAGE"][:-1]} == {1}


async def test_pending_period_saves_nothing_then_recovers(hass, freezer):
    """A period that is not ready leaves no gap, and the next update imports everything."""
    freezer.move_to(NOW)
    api = FakeAPI()
    api.pending = {"2026-02-09"}
    coordinator = make_coordinator(hass, api)
    statistic = "smarthub:smarthub_gas_sensor_123456_11111"

    async def stats():
        await async_wait_recording_done(hass)
        return (await get_instance(hass).async_add_executor_job(
            statistics_during_period, hass, dt_util.utc_from_timestamp(0), None, {statistic}, "hour", None, {"sum"}
        )).get(statistic, [])

    await coordinator._insert_statistics(LOCATION, Aggregation.HOURLY, GAS_INDUSTRY)
    assert await stats() == []

    api.pending = set()
    await coordinator._insert_statistics(LOCATION, Aggregation.HOURLY, GAS_INDUSTRY)
    rows = await stats()
    assert rows[0]["start"] == datetime(2026, 1, 10, tzinfo=ZONE).timestamp()
    assert all(b["sum"] > a["sum"] for a, b in zip(rows, rows[1:]))


async def test_setup_does_not_wait_for_history(hass, freezer):
    """Setup finishes before the history import, which then runs in the background."""
    freezer.move_to(NOW)
    api = AsyncMock(timezone="America/Chicago")
    release = asyncio.Event()

    async def get_energy_data(**kwargs):
        if kwargs["aggregation"] != Aggregation.MONTHLY:
            await release.wait()
        return await FakeAPI().get_energy_data(**kwargs)

    api.get_energy_data.side_effect = get_energy_data
    api.get_service_locations = AsyncMock(return_value=[LOCATION])
    entry = MockConfigEntry(domain=DOMAIN, data=FORM, unique_id="x")
    entry.add_to_hass(hass)
    with patch("custom_components.smarthub.SmartHubAPI", return_value=api):
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.LOADED
        assert [state.attributes["device_class"] for state in hass.states.async_all("sensor") if state.state != "unavailable"] == ["energy"]
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    gas = [state for state in hass.states.async_all("sensor") if state.attributes.get("device_class") == "gas"]
    assert len(gas) == 1
    assert float(gas[0].state) > 0
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("history_start", "result_type", "errors"),
    [
        ("2026-01-06", FlowResultType.CREATE_ENTRY, None),
        ("2099-01-01", FlowResultType.FORM, {"history_start": "future_history_start"}),
    ],
)
async def test_form_history_start(hass, history_start, result_type, errors):
    """A past date is stored and a future one is refused."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with (
        patch("custom_components.smarthub.config_flow.SmartHubAPI.get_token", return_value="t"),
        patch("custom_components.smarthub.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**FORM, "history_start": history_start}
        )
    assert result["type"] is result_type
    assert result.get("errors") == errors
    if errors is None:
        assert result["data"]["history_start"] == history_start
