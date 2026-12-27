"""Tests for gas meters that are only read for the bill."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.smarthub.api import Aggregation, SmartHubAPI, SmartHubLocation
from custom_components.smarthub.const import DOMAIN, ELECTRIC_SERVICE
from custom_components.smarthub.sensor import SmartHubDataUpdateCoordinator

ZONE = ZoneInfo("America/Chicago")
MONTHLY = "smarthub:smarthub_gas_sensor_monthly_123456_11111"
LOCATION = SmartHubLocation(id="11111", service=ELECTRIC_SERVICE, description="home", provider="Coop", has_gas=True)


def reply(periods, unit="UNITS"):
    """Build a billing-only reply. A period is (year, named month, usage) and starts on the 3rd of the month before."""
    points, intervals = [], {}
    for year, month, usage in periods:
        x = int(datetime(year, month, 1, tzinfo=ZoneInfo("UTC")).timestamp() * 1000)
        end = datetime(year, month, 3, tzinfo=ZONE)
        start = (end.replace(day=1) - timedelta(days=1)).replace(day=3)
        points.append({"x": x, "y": usage})
        intervals[str(x)] = {"interval": {"start": int(start.timestamp() * 1000), "end": int(end.timestamp() * 1000)}}
    meters = [{"seriesId": "1", "flowDirection": "FORWARD", "unitOfMeasure": unit}]
    return {"data": {"GAS": [{
        "type": "USAGE", "unitOfMeasure": unit, "hasDaily": False, "hasHourly": False,
        "xToOrderedInterval": intervals, "meters": meters if points else [],
        "series": [{"name": "1", "data": points}] if points else [],
    }]}}


@pytest.fixture
def periods():
    """Billing periods SmartHub has. Tests change these."""
    return [(2026, 1, 80.0), (2026, 2, 90.0), (2026, 3, 70.0)]


def make_coordinator(hass, periods, unit="UNITS", **data):
    """Create a coordinator whose API answers with the periods named after a requested month."""
    api = SmartHubAPI("a@example.com", "x", "123456", "America/Chicago", "", "test.smarthub.coop")

    async def get_energy_data(location, aggregation, start_datetime=None, industry="ELECTRIC", end_datetime=None):
        found = []
        if aggregation == Aggregation.MONTHLY:
            end = end_datetime or datetime.now(ZONE)
            found = [p for p in periods if start_datetime <= datetime(p[0], p[1], 1, tzinfo=ZONE) <= end]
        return api.parse_usage(reply(found, unit), industry)

    api.get_energy_data = AsyncMock(side_effect=get_energy_data)
    entry = MockConfigEntry(
        domain=DOMAIN, data={"account_id": "123456", "history_start": "2025-12-15", **data}, unique_id="x"
    )
    return SmartHubDataUpdateCoordinator(hass, api, timedelta(hours=6), entry)


async def read_stats(hass):
    """Return the start, state and sum of the billing periods."""
    await async_wait_recording_done(hass)
    rows = (await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, dt_util.utc_from_timestamp(0), None, {MONTHLY}, "hour", None, {"state", "sum"}
    )).get(MONTHLY, [])
    return [(datetime.fromtimestamp(row["start"], ZONE).strftime("%Y-%m-%d %H:%M"), row["state"], row["sum"]) for row in rows]


async def test_billing_periods_are_imported(hass, freezer, periods):
    """Periods are stored once on their first day, then corrected and extended without double counting."""
    freezer.move_to("2026-03-20T15:30:00+00:00")
    coordinator = make_coordinator(hass, periods, gas_unit="CCF")

    result = await coordinator._update_gas(LOCATION)
    assert result["value"] == 7000
    expected = [("2025-12-03 00:00", 8000, 8000), ("2026-01-03 00:00", 9000, 17000), ("2026-02-03 00:00", 7000, 24000)]
    assert await read_stats(hass) == expected
    requested = {call.kwargs["aggregation"] for call in coordinator.api.get_energy_data.call_args_list}
    assert requested == {Aggregation.MONTHLY}

    await coordinator._update_gas(LOCATION)
    assert await read_stats(hass) == expected

    freezer.move_to("2026-04-10T15:30:00+00:00")
    periods[2] = (2026, 3, 75.0)
    periods.append((2026, 4, 40.0))
    await coordinator._update_gas(LOCATION)
    assert await read_stats(hass) == [*expected[:2], ("2026-02-03 00:00", 7500, 24500), ("2026-03-03 00:00", 4000, 28500)]


async def test_new_month_without_bill_uses_last_one(hass, freezer, periods):
    """On the 1st the last bill is still reported, and hourly usage is not requested."""
    freezer.move_to("2026-04-01T15:30:00+00:00")
    coordinator = make_coordinator(hass, periods, gas_unit="CCF")
    assert (await coordinator._update_gas(LOCATION))["value"] == 7000
    assert {call.kwargs["aggregation"] for call in coordinator.api.get_energy_data.call_args_list} == {Aggregation.MONTHLY}


@pytest.mark.parametrize(
    ("unit", "data", "expected"),
    [("UNITS", {}, None), ("CCF", {"gas_unit": "M3"}, 7000), ("THERM", {"gas_unit": "CCF"}, None)],
)
async def test_configured_unit_only_fills_in(hass, freezer, periods, unit, data, expected):
    """The setting is used only if SmartHub names no unit. Nothing is stored in an unknown one."""
    freezer.move_to("2026-03-20T15:30:00+00:00")
    result = await make_coordinator(hass, periods, unit, **data)._update_gas(LOCATION)
    assert (result or {}).get("value") == expected
    assert bool(await read_stats(hass)) == (expected is not None)
