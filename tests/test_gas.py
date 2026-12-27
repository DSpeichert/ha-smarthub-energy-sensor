"""Tests for gas usage."""
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.smarthub.api import Aggregation, SmartHubAPI, SmartHubLocation
from custom_components.smarthub.const import (
    DOMAIN,
    ELECTRIC_SERVICE,
    ENERGY_SENSOR_KEY,
    GAS_INDUSTRY,
    GAS_SENSOR_KEY,
)
from custom_components.smarthub.sensor import (
    SmartHubDataUpdateCoordinator,
    SmartHubGasSensor,
)

HOUR = 3600 * 1000
DAY = 24 * HOUR
START = 1762214400000  # 2025-11-04 00:00 in the utility's wall-clock time
GAS_HOURLY = "smarthub:smarthub_gas_sensor_123456_11111"
GAS_DAILY = "smarthub:smarthub_gas_sensor_daily_123456_11111"


def response(industry, points, unit):
    """Build a poll response shaped like the ones SmartHub returns."""
    meter = {"industry": industry, "meterNumber": "1", "seriesId": "1", "flowDirection": "FORWARD", "unitOfMeasure": unit}
    series = {"name": "1", "meterNumber": "1", "data": [{"x": x, "y": y} for x, y in points]}
    costs = {**series, "data": [{"x": x, "y": 999} for x, _ in points]}
    return {
        "status": "COMPLETE",
        "data": {industry: [
            {"type": "USAGE", "unitOfMeasure": unit, "meters": [meter], "series": [series]},
            {"type": "COST", "unitOfMeasure": unit, "meters": [meter], "series": [costs]},
        ]},
    }


@pytest.fixture
def location():
    """A location with electricity and gas."""
    return SmartHubLocation(id="11111", service=ELECTRIC_SERVICE, description="home", provider="Coop", has_gas=True)


@pytest.fixture
def points():
    """Readings per industry and aggregation. Tests change these."""
    return {
        ("ELECTRIC", "HOURLY"): [(START, 1), (START + HOUR, 2)],
        ("ELECTRIC", "DAILY"): [(START, 3)],
        ("ELECTRIC", "MONTHLY"): [(START, 30)],
        ("GAS", "HOURLY"): [(START + i * HOUR // 4, 1) for i in range(8)],
        ("GAS", "DAILY"): [(START, 8), (START + DAY, 5)],
        ("GAS", "MONTHLY"): [(START, 13)],
    }


@pytest.fixture
def unit():
    """The gas unit the utility reports."""
    return "FT3"


@pytest.fixture
def timezone():
    """The configured utility time zone."""
    return "UTC"


@pytest.fixture
def coordinator(hass, location, points, unit, timezone):
    """A coordinator on a real API client whose network calls are replaced."""
    api = SmartHubAPI("a@example.com", "x", "123456", timezone, "", "test.smarthub.coop")

    async def get_energy_data(location, aggregation, start_datetime=None, industry="ELECTRIC", end_datetime=None):
        found = points[(industry, aggregation.value)]
        if isinstance(found, Exception):
            raise found
        if found is None:  # still PENDING after all retries
            return None
        return api.parse_usage(response(industry, found, unit if industry == "GAS" else "KWH"), industry)

    api.get_energy_data = get_energy_data
    api.get_service_locations = AsyncMock(return_value=[location])
    entry = MockConfigEntry(domain=DOMAIN, data={"account_id": "123456"}, unique_id="x")
    return SmartHubDataUpdateCoordinator(hass, api, timedelta(hours=6), entry)


async def read_stats(hass):
    """Return state and sum for every SmartHub statistic."""
    await async_wait_recording_done(hass)
    return await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, dt_util.utc_from_timestamp(0), None, None, "hour", None, {"state", "sum"}
    )


async def test_gas_statistics_and_sensor(hass, coordinator, location):
    """Gas is imported in cubic feet, without the cost series, next to electricity."""
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    stats = await read_stats(hass)

    assert [row["state"] for row in stats[GAS_HOURLY]] == [4, 4]
    assert [row["sum"] for row in stats[GAS_DAILY]] == [8, 13]
    assert stats["smarthub:smarthub_energy_sensor_123456_11111"][-1]["sum"] == 3

    entry = MockConfigEntry(domain=DOMAIN, data={"account_id": "123456"}, unique_id="x")
    sensor = SmartHubGasSensor(coordinator, entry, entry.data, location)
    assert (sensor.native_value, sensor.native_unit_of_measurement, sensor.device_class) == (13, "ft³", "gas")
    assert sensor.unique_id == "x_11111_gas"
    assert sensor.available


@pytest.mark.parametrize(("unit", "expected"), [("CCF", 1300), ("MCF", 13000), ("M3", pytest.approx(459.09, abs=0.01))])
async def test_gas_units(coordinator, expected):
    """Every known volume unit is converted to cubic feet."""
    await coordinator.async_refresh()
    assert coordinator.data["11111"][GAS_SENSOR_KEY]["value"] == expected


@pytest.mark.parametrize("unit", ["KWH", None])
async def test_gas_unknown_unit_is_skipped(hass, coordinator):
    """An unknown unit is not stored as cubic feet."""
    await coordinator.async_refresh()
    assert coordinator.data["11111"][GAS_SENSOR_KEY] is None
    assert GAS_HOURLY not in await read_stats(hass)


@pytest.mark.parametrize("timezone", ["UTC", "America/Chicago", "Asia/Tokyo"])
async def test_repeated_updates_do_not_double_count(hass, coordinator, points):
    """Importing the same readings again, then a new one, keeps the totals right in any time zone."""
    await hass.config.async_set_time_zone("America/Chicago")
    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    points[("GAS", "DAILY")].append((START + 2 * DAY, 7))
    points[("GAS", "HOURLY")].append((START + 2 * HOUR, 3))
    for _ in range(2):
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        await async_wait_recording_done(hass)

    stats = await read_stats(hass)
    assert [row["sum"] for row in stats[GAS_DAILY]] == [8, 13, 20]
    assert [row["sum"] for row in stats[GAS_HOURLY]] == [4, 8, 11]


@pytest.mark.parametrize("problem", [None, RuntimeError("boom")])
async def test_gas_problem_keeps_last_value_and_electricity(coordinator, points, problem):
    """A gas failure keeps the last gas value and does not affect electricity."""
    await coordinator.async_refresh()
    for aggregation in Aggregation:
        points[("GAS", aggregation.value)] = problem
    points[("ELECTRIC", "MONTHLY")] = [(START, 31)]
    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert coordinator.data["11111"][ENERGY_SENSOR_KEY] == 31
    assert coordinator.data["11111"][GAS_SENSOR_KEY]["value"] == 13


async def test_daily_zeros_for_hourly_request_are_skipped(hass, coordinator, points, monkeypatch):
    """A sparse answer to an hourly request does not lower the running total."""
    monkeypatch.setattr("custom_components.smarthub.sensor.RETRY_DELAY", 0)
    await coordinator.async_refresh()
    await async_wait_recording_done(hass)
    points[("GAS", "HOURLY")] = [(START, 0), (START + DAY, 0), (START + 2 * DAY, 0)]
    await coordinator.async_refresh()
    assert [row["sum"] for row in (await read_stats(hass))[GAS_HOURLY]] == [4, 8]


async def test_first_import_pending(coordinator, points):
    """A first import that is still PENDING does not raise."""
    points[("ELECTRIC", "HOURLY")] = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success


@pytest.mark.parametrize("timezone", ["America/Chicago"])
async def test_month_start_uses_utility_timezone(coordinator, location, freezer):
    """The gas request starts at the utility's midnight on the 1st of the previous month."""
    freezer.move_to("2026-11-01T03:00:00+00:00")  # still October 31 in Chicago
    coordinator._insert_statistics = AsyncMock()
    coordinator.api.get_energy_data = AsyncMock(return_value=None)

    await coordinator._update_gas(location)

    start = coordinator.api.get_energy_data.call_args.kwargs["start_datetime"]
    assert start.isoformat() == "2026-09-01T00:00:00-05:00"


async def test_no_gas_requests_without_gas_meter(coordinator, location, points):
    """Locations without gas are not asked for it."""
    location.has_gas = False
    for aggregation in Aggregation:
        del points[("GAS", aggregation.value)]
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert GAS_SENSOR_KEY not in coordinator.data["11111"]


async def test_request_names_the_industry(location):
    """The poll request asks for gas."""
    api = SmartHubAPI("a@example.com", "x", "123456", "UTC", "", "test.smarthub.coop")
    api.token = "t"
    reply = AsyncMock(status=200)
    reply.json.return_value = response("GAS", [(START, 2)], "FT3")
    session = Mock()
    session.post.return_value.__aenter__ = AsyncMock(return_value=reply)
    session.post.return_value.__aexit__ = AsyncMock(return_value=False)
    api._get_session = AsyncMock(return_value=session)

    data = await api.get_energy_data(location, Aggregation.DAILY, industry=GAS_INDUSTRY)

    assert session.post.call_args.kwargs["json"]["industries"] == ["GAS"]
    assert data["USAGE"][0]["consumption"] == 2


@pytest.mark.parametrize(
    ("services", "industries", "expected"),
    [(["ELEC", "GAS"], ["ELECTRIC", "GAS"], True), (["ELEC", "NGAS"], [], True), (["ELEC"], ["ELECTRIC"], False)],
)
def test_location_has_gas(services, industries, expected):
    """Gas is detected from the industries or the service codes."""
    api = SmartHubAPI("a@example.com", "x", "123456", "UTC", "", "test.smarthub.coop")
    locations = api.parse_locations([{
        "services": services,
        "serviceToProviders": {"ELEC": ["ELEC"]},
        "serviceToServiceDescription": {"|".join(services): "Services"},
        "serviceLocationToIndustries": {"1": industries},
        "serviceLocationToUserDataServiceLocationSummaries": {"1": [{"services": services, "description": "home"}]},
    }])
    assert [location.has_gas for location in locations] == [expected]
