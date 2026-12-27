"""SmartHub energy sensor platform."""
from __future__ import annotations

import logging
import asyncio
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any, Dict, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMetaData,
)

try:
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:
    from enum import Enum
    class StatisticMeanType(str, Enum):
        NONE = "none"
        MEAN = "mean"
        MAX = "max"
        MIN = "min"


from .api import Aggregation, SmartHubAPI, SmartHubLocation
from .exceptions import (
    SmartHubAuthenticationError,
    SmartHubError as SmartHubAPIError,
)
from .const import (
    DOMAIN,
    ENERGY_SENSOR_KEY,
    GAS_SENSOR_KEY,
    ELECTRIC_INDUSTRY,
    GAS_INDUSTRY,
    UNIT_KEY,
    ATTR_LAST_READING_TIME,
    ATTR_ACCOUNT_ID,
    ATTR_LOCATION_ID,
    LOCATION_KEY,
    CONF_HISTORY_START,
    CONF_GAS_UNIT,
    BILLING_ONLY_KEY,
    HISTORICAL_IMPORT_DAYS,
    HOURLY_REQUEST_DAYS,
    DAILY_REQUEST_DAYS,
    MONTHLY_REQUEST_DAYS,
    MONTHLY_LOOKBACK_DAYS,
    MAX_RETRIES,
    RETRY_DELAY,
    METER_NAME,
)

_LOGGER = logging.getLogger(__name__)

# Gas is stored in cubic feet, whichever volume unit the utility reports.
GAS_UNIT_TO_CUBIC_FEET = {
    "FT3": 1,
    "CF": 1,
    "CCF": 100,
    "MCF": 1000,
    "M3": 35.314666721,
}


REQUEST_DAYS = {
    Aggregation.HOURLY: HOURLY_REQUEST_DAYS,
    Aggregation.DAILY: DAILY_REQUEST_DAYS,
    Aggregation.MONTHLY: MONTHLY_REQUEST_DAYS,
}


def gas_to_cubic_feet(data: Optional[Dict[str, Any]], configured_unit: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Convert parsed gas usage to cubic feet, or return None if there is nothing usable.

    The configured unit is only used if SmartHub does not name one.
    """
    if not data or not data.get("USAGE"):
        return None

    unit = str(data.get(UNIT_KEY) or "UNITS").upper()
    if unit == "UNITS" and configured_unit:
        unit = configured_unit
    factor = GAS_UNIT_TO_CUBIC_FEET.get(unit)
    if factor is None:
        _LOGGER.warning("Gas usage is reported in an unsupported unit, skipping it: %s. If this is UNITS, set the gas unit from your bill by reconfiguring SmartHub", unit)
        return None

    return {
        **data,
        "USAGE": [
            {**usage, "consumption": usage["consumption"] * factor}
            for usage in data["USAGE"]
        ],
    }


def is_daily_spaced(usage: list[Dict[str, Any]]) -> bool:
    """Return True if every reading is at least a day apart (allowing for a DST change)."""
    times = [reading["reading_time"].timestamp() for reading in usage]
    return len(times) > 1 and all(b - a >= 23 * 3600 for a, b in zip(times, times[1:]))


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the SmartHub sensor platform."""
    _LOGGER.debug("Setting up SmartHub sensor platform")

    config: Dict[str, Any] = config_entry.data

    coordinator = config_entry.runtime_data

    # Ensure that it is the smartHub coordinator
    assert type(coordinator) is SmartHubDataUpdateCoordinator

    last_locations_consumption = coordinator.data.values()

    # Create sensor entities for each location
    entities = []
    for last_consumption in last_locations_consumption:
      entities.append(
          SmartHubEnergySensor(
              coordinator=coordinator,
              config_entry=config_entry,
              config=config,
              location=last_consumption.get(LOCATION_KEY),
          )
      )
      if last_consumption.get(LOCATION_KEY).has_gas:
        entities.append(
            SmartHubGasSensor(
                coordinator=coordinator,
                config_entry=config_entry,
                config=config,
                location=last_consumption.get(LOCATION_KEY),
            )
        )

    async_add_entities(entities)
    _LOGGER.debug(f"{len(entities)} SmartHub sensor entities added successfully")


class SmartHubDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching SmartHub data."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: SmartHubAPI,
        update_interval: timedelta,
        config_entry: str,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{config_entry.entry_id}",
            update_interval=update_interval,
        )
        self.api = api
        self.account_id = config_entry.data.get('account_id','unknown')
        self.history_start: Optional[str] = config_entry.data.get(CONF_HISTORY_START)
        self.gas_unit: Optional[str] = config_entry.data.get(CONF_GAS_UNIT)
        self.import_history = True

    async def _async_update_data(self) -> Dict[str, Any]:
        """Fetch data from the SmartHub API."""
        try:
            _LOGGER.debug("Fetching data from SmartHub API")

            # force a logout of the session
            self.api.token = None

            locations = await self.api.get_service_locations()

            entity_response = {}

            for location in locations:
              # Because SmartHub provides historical usage/cost with delay of a
              # number of hours we need to insert data into statistics.
              if self.import_history:
                await self._insert_statistics(location, Aggregation.HOURLY)
                await self._insert_statistics(location, Aggregation.DAILY)

              # Fetch monthly information for entity value
              # The month boundary is local to the utility: a naive datetime.now() uses the
              # host's zone (often UTC on Home Assistant OS), which starts the month-to-date
              # window several hours early or late around the 1st.
              first_day_of_current_month = datetime.now(ZoneInfo(self.api.timezone)).replace(
                  day=1, hour=0, minute=0, second=0, microsecond=0
              )

              data = await self.api.get_energy_data(location=location, start_datetime=first_day_of_current_month, aggregation=Aggregation.MONTHLY)

              if data.get("USAGE", None) is None or len(data.get("USAGE", None)) == 0:
                  _LOGGER.warning("No data received from SmartHub API for location %s", location)
                  # Return previous data if available, otherwise empty dict
                  entity_response[location.id] = {
                    ENERGY_SENSOR_KEY: 0, # no data - no energy usage for the entity.
                    ATTR_LAST_READING_TIME: first_day_of_current_month,  # already in the utility's time zone, e.g. 2026-02-01T00:00:00-05:00
                    LOCATION_KEY: location,
                    METER_NAME: data.get(METER_NAME, None)
                  }
                  continue

              last_reading = data.get("USAGE")[-1]
              _LOGGER.debug("Successfully fetched data: %s for location: %s", last_reading, location)

              entity_response[location.id] = {
                ENERGY_SENSOR_KEY: last_reading['consumption'],
                ATTR_LAST_READING_TIME: last_reading['reading_time'],
                LOCATION_KEY: location,
                METER_NAME: data.get(METER_NAME, None)
              }

            for location in locations:
              if self.import_history and location.has_gas and location.id in entity_response:
                entity_response[location.id][GAS_SENSOR_KEY] = await self._update_gas(location)

            return entity_response

        except SmartHubAuthenticationError as e:
            _LOGGER.error("Authentication error fetching SmartHub data: %s", e)
            # For auth errors, we want to raise UpdateFailed to trigger retry
            # but also ensure the API will refresh authentication on next attempt
            raise UpdateFailed(f"Authentication failed: {e}") from e
        except SmartHubAPIError as e:
            _LOGGER.error("Error fetching data from SmartHub API: %s", e)
            raise UpdateFailed(f"Error communicating with SmartHub API: {e}") from e
        except Exception as e:
            _LOGGER.exception("Unexpected error fetching SmartHub data: %s", e)
            raise UpdateFailed(f"Unexpected error: {e}") from e


    async def _update_gas(self, location: SmartHubLocation) -> Optional[Dict[str, Any]]:
        """Import gas statistics and return the latest billing period's usage.

        A gas problem is logged and keeps the last value, so it never affects electricity.
        """
        previous = ((self.data or {}).get(location.id) or {}).get(GAS_SENSOR_KEY)
        try:
            # Start a month early: a new month has no usage until its billing period is available
            first_day_of_current_month = datetime.now(ZoneInfo(self.api.timezone)).replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            data = await self.api.get_energy_data(
                location=location,
                start_datetime=(first_day_of_current_month - timedelta(days=1)).replace(day=1),
                aggregation=Aggregation.MONTHLY,
                industry=GAS_INDUSTRY,
            )
            billing_only = bool(data and data.get("USAGE") and data.get(BILLING_ONLY_KEY))
            data = gas_to_cubic_feet(data, self.gas_unit)

            if not billing_only:
                await self._insert_statistics(location, Aggregation.HOURLY, GAS_INDUSTRY)
                await self._insert_statistics(location, Aggregation.DAILY, GAS_INDUSTRY)
            elif data is not None:
                await self._insert_statistics(location, Aggregation.MONTHLY, GAS_INDUSTRY)
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("Could not update gas usage for location %s: %s", location, e)
            return previous

        if data is None:
            return previous

        return {
            "value": data["USAGE"][-1]["consumption"],
            ATTR_LAST_READING_TIME: data["USAGE"][-1]["reading_time"],
            METER_NAME: data.get(METER_NAME),
        }

    async def _fetch_usage(self, location, aggregation: Aggregation, industry: str, start_datetime, end_datetime=None) -> Optional[Dict[str, Any]]:
        """Return usage for a period, empty if there is none, or None if SmartHub did not finish the report."""
        for attempt in range(1, MAX_RETRIES + 1):
            data = await self.api.get_energy_data(
                location=location,
                aggregation=aggregation,
                start_datetime=start_datetime,
                industry=industry,
                end_datetime=end_datetime,
            )
            if data is None or industry != GAS_INDUSTRY:
                return data

            data = gas_to_cubic_feet(data, self.gas_unit) or {}
            if aggregation == Aggregation.MONTHLY and data:
                # Record a billing period when it starts, not on the 1st of the month it is named after
                data["USAGE"] = [
                    {**reading, "reading_time": reading.get("period_start", reading["reading_time"]).replace(minute=0, second=0, microsecond=0)}
                    for reading in data["USAGE"]
                ]
            # SmartHub sometimes answers an hourly request with a few daily zeros. Importing
            # those would lower the running total and show up as a negative day.
            if aggregation != Aggregation.HOURLY or not is_daily_spaced(data.get("USAGE", [])):
                return data
            if attempt < MAX_RETRIES:
                await asyncio.sleep(RETRY_DELAY)

        _LOGGER.warning("SmartHub returned daily gas readings for an hourly request from %s, skipping them", start_datetime)
        return {}

    async def _fetch_history(self, location, aggregation: Aggregation, industry: str) -> Optional[Dict[str, Any]]:
        """Return all usage for the first import, requested in short periods.

        Returns None if any period is not ready. Later updates only look back two days,
        so importing the rest would leave a gap that is never filled.
        """
        now = datetime.now(ZoneInfo(self.api.timezone)).replace(minute=0, second=0, microsecond=0)
        if self.history_start:
            first_day = date.fromisoformat(self.history_start)
            start = now.replace(year=first_day.year, month=first_day.month, day=first_day.day, hour=0)
        else:
            start = now.replace(hour=0) - timedelta(days=HISTORICAL_IMPORT_DAYS)
        step = timedelta(days=REQUEST_DAYS[aggregation])

        history: Dict[str, Any] = {}
        while start < now:
            end = min(start + step, now)
            data = await self._fetch_usage(location, aggregation, industry, start, end)
            if data is None:
                _LOGGER.warning(
                    "SmartHub did not finish the %s %s report from %s to %s. The first import is tried again at the next update",
                    industry, aggregation.label, start, end,
                )
                return None
            for key, value in data.items():
                if key in ("USAGE", "USAGE_RETURN"):
                    # A period can include the start of the next one, whose own readings are complete
                    value = [
                        reading for reading in history.get(key, [])
                        if not value or reading["reading_time"] < value[0]["reading_time"]
                    ] + value
                history[key] = value
            start = end
        return history

    # https://github.com/tronikos/opower/ was used as a model for how to populate
    # hourly metrics when access to realtime information is not possible via
    # utility dashboards.
    async def _insert_statistics(self, location, aggregation: Aggregation, industry: str = ELECTRIC_INDUSTRY):
        """Retrieve energy usage data asynchronously with retry logic. Always backfills the data overwriting the history based on the collection window."""
        is_gas = industry == GAS_INDUSTRY
        kind = "Gas" if is_gas else "Energy"
        consumption_statistic_id = f"{DOMAIN}:smarthub_{kind.lower()}_sensor{aggregation.suffix}_{self.account_id}_{location.id}"
        return_statistic_id = f"{DOMAIN}:smarthub_{kind.lower()}_return_sensor{aggregation.suffix}_{self.account_id}_{location.id}"

        consumption_unit_class = (
            VolumeConverter.UNIT_CLASS if is_gas else EnergyConverter.UNIT_CLASS
        )
        consumption_unit = (
            UnitOfVolume.CUBIC_FEET if is_gas else UnitOfEnergy.KILO_WATT_HOUR
        )
        consumption_metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{location.provider} SmartHub {kind} {aggregation.label} Usage - {self.account_id} - {location.description}",
            source=DOMAIN,
            statistic_id=consumption_statistic_id,
            unit_class=consumption_unit_class, # required in 2025.11
            unit_of_measurement=consumption_unit,
        )

        return_metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{location.provider} SmartHub {kind} {aggregation.label} Return - {self.account_id} - {location.description}",
            source=DOMAIN,
            statistic_id=return_statistic_id,
            unit_class=consumption_unit_class, # required in 2025.11
            unit_of_measurement=consumption_unit,
        )

        last_stat = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, consumption_statistic_id, True, set()
        )
        _LOGGER.debug("last_stat for %s: %s", aggregation.label, last_stat)

        smarthub_data = {}
        if not last_stat:
            _LOGGER.debug("Updating %s statistic for the first time", aggregation.label)
            consumption_sum = 0.0
            return_sum      = 0.0
            last_stats_time = None

            # Load read data for use in populating statistics
            smarthub_data = await self._fetch_history(location, aggregation, industry)

            if not smarthub_data or not smarthub_data.get("USAGE"):
              _LOGGER.warning("No %s data received from SmartHub API for location %s to populate historical %s stats", industry, location, aggregation.label)
              return
        else:
            _LOGGER.debug("Checking if data migration is needed for %s...", aggregation.label)
            migrated = False
            # SmartHub doesn't hvae any current migrations - this sample code was left
            # from the opower version
            #migrated = await self._async_maybe_migrate_statistics(
            #    account.utility_account_id,
            #    {
            #        cost_statistic_id: compensation_statistic_id,
            #        consumption_statistic_id: return_statistic_id,
            #    },
            #    {
            #        cost_statistic_id: cost_metadata,
            #        compensation_statistic_id: compensation_metadata,
            #        consumption_statistic_id: consumption_metadata,
            #        return_metadata: return_metadata,
            #    },
            #)
            if migrated:
                # Skip update to avoid working on old data since the migration is done
                # asynchronously. Update the statistics in the next refresh in 12h.
                _LOGGER.debug(
                    "Statistics migration completed. Skipping update for now"
                )
                return

            # Update reads...
            # Load read data for use in populating statistics
            start_datetime = datetime.fromtimestamp(last_stat[consumption_statistic_id][0]["start"], tz=timezone.utc)

            # always backdate the start_datetime to ensure no gaps in recorded data
            start_datetime = start_datetime - timedelta(days=MONTHLY_LOOKBACK_DAYS if aggregation == Aggregation.MONTHLY else 2)

            _LOGGER.debug("Fetching %s statistics from %s", aggregation.label, start_datetime)
            smarthub_data = await self._fetch_usage(location, aggregation, industry, start_datetime)

            if not smarthub_data or not smarthub_data.get("USAGE"):
              _LOGGER.warning("No data received from SmartHub API for location %s to populate historical %s stats", location, aggregation.label)
              # No new data to record in statatistics
              return

            start = smarthub_data.get("USAGE")[0].get("reading_time")
            _LOGGER.debug("Getting %s statistics at: %s", aggregation.label, start)

            # In the common case there should be a previous statistic at start time
            # so we only need to fetch one statistic. If there isn't any, fetch all.
            # Counterintutitively - but consistent with opower - this aligns the
            # last Stats collection with the data collected form the server - then imports
            # and overrights all the data after that point. The opower logic is that the
            # data might be refreshed, or have collection gaps that are fixed.
            # Its duplicated for SmartHub as it seems reasonable.
            for end in (start + timedelta(seconds=1), None):
                stats = await get_instance(self.hass).async_add_executor_job(
                    statistics_during_period,
                    self.hass,
                    start,
                    end,
                    {
                        consumption_statistic_id,
                        return_statistic_id,
                    },
                    # Rows are looked up by their exact start. A "day" bucket starts at midnight in
                    # Home Assistant's time zone, which counts a day twice if the utility's differs.
                    "hour",
                    None,
                    {"sum"},
                )
                if stats:
                    break
                if end:
                    _LOGGER.debug(
                        "Not found. Trying to find the oldest statistic after %s",
                        start,
                    )
            # We are in this code path only if get_last_statistics found a stat
            # so statistics_during_period should also have found at least one.
            assert stats

            def _safe_get_sum(records: list[Any]) -> float:
                if records and "sum" in records[0]:
                    return float(records[0]["sum"])
                return 0.0

            consumption_sum = _safe_get_sum(stats.get(consumption_statistic_id, []))
            return_sum    = _safe_get_sum(stats.get(return_statistic_id, []))
            last_stats_time = stats[consumption_statistic_id][0]["start"]

            _LOGGER.info(f"Updating %s statistics since %s", aggregation.label, last_stats_time)

        consumption_statistics = []
        return_statistics      = []

        for cost_read in smarthub_data.get("USAGE", []):
            start = cost_read.get("reading_time")
            if last_stats_time is not None and start.timestamp() <= last_stats_time:
                continue

            consumption_state = max(0, cost_read.get("consumption"))
            consumption_sum += consumption_state

            consumption_statistics.append(
                StatisticData(
                    start=start, state=consumption_state, sum=consumption_sum
                )
            )

        for return_read in smarthub_data.get("USAGE_RETURN", []):
            start = return_read.get("reading_time")
            if last_stats_time is not None and start.timestamp() <= last_stats_time:
                continue

            return_state = max(0, return_read.get("consumption"))
            return_sum += return_state

            return_statistics.append(
                StatisticData(
                    start=start, state=return_state, sum=return_sum
                )
            )

        # If the location description is blank, use the meter name instead.
        if location.description == "":
          consumption_metadata["name"]=f"{location.provider} SmartHub {kind} {aggregation.label} Usage - {self.account_id} - {smarthub_data.get(METER_NAME, None)}"
          return_metadata["name"]=f"{location.provider} SmartHub {kind} {aggregation.label} Return - {self.account_id} - {smarthub_data.get(METER_NAME, None)}"

        _LOGGER.info(
            "Adding %s statistics for %s",
            len(consumption_statistics),
            consumption_statistic_id,
        )
        async_add_external_statistics(
            self.hass, consumption_metadata, consumption_statistics
        )

        if "USAGE_RETURN" in smarthub_data:
          _LOGGER.info(
            "Adding %s return statistics for %s",
            len(return_statistics),
            return_statistic_id,
          )
          async_add_external_statistics(
            self.hass, return_metadata, return_statistics
          )


class SmartHubEnergySensor(CoordinatorEntity, SensorEntity):
    """Representation of a SmartHub energy sensor."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_icon = "mdi:lightning-bolt"

    def __init__(
        self,
        coordinator: SmartHubDataUpdateCoordinator,
        config_entry: ConfigEntry,
        config: Dict[str, Any],
        location: SmartHubLocation,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)

        self._config_entry = config_entry
        self._config = config
        self._attr_unique_id = f"{config_entry.unique_id}_{location.id}_energy"
        self.location = location

        # Extract account info for naming
        account_id = config.get("account_id", "Unknown")

        self._attr_name = f"{self.location.provider} SmartHub Energy Monthly Usage - {account_id} {self.location.description}"

        _LOGGER.debug("Initialized SmartHub energy sensor with unique_id: %s", self._attr_unique_id)

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return self.coordinator.last_update_success and self.native_value is not None

    @property
    def native_value(self) -> Optional[float]:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return None

        value = self.coordinator.data.get(self.location.id, {}).get(ENERGY_SENSOR_KEY, None)
        if value is None:
            _LOGGER.debug("No energy usage value found in coordinator data")
            return None

        try:
            return float(value)
        except (ValueError, TypeError) as e:
            _LOGGER.warning("Could not convert energy value '%s' to float: %s", value, e)
            return None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return additional state attributes."""
        attributes = {
            ATTR_ACCOUNT_ID: self._config.get("account_id"),
            ATTR_LOCATION_ID: self.location.id,
        }

        # Add last reading time & meter name if available
        if self.coordinator.data:
            last_reading = self.coordinator.data.get(self.location.id).get(ATTR_LAST_READING_TIME)
            if last_reading:
                attributes[ATTR_LAST_READING_TIME] = last_reading

            meter_name = self.coordinator.data.get(self.location.id).get(METER_NAME)
            if meter_name:
                attributes[METER_NAME] = meter_name

        return attributes

    @property
    def device_info(self) -> Dict[str, Any]:
        """Return device information."""
        account_id = self._config.get("account_id", "Unknown")
        host = self._config.get("host", "Unknown")

        return {
            "identifiers": {(DOMAIN, self._config_entry.unique_id or self._config_entry.entry_id)},
            "name": f"{self.location.provider} SmartHub Energy Monthly Usage ({account_id} - {self.location.description})",
            "manufacturer": "SmartHub Coop",
            "model": "Energy Monitor",
            "configuration_url": f"https://{host}",
        }


class SmartHubGasSensor(SmartHubEnergySensor):
    """Gas used in the latest billing period, for a location that also has a gas meter."""

    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_FEET
    _attr_icon = "mdi:fire"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the sensor."""
        super().__init__(*args, **kwargs)
        self._attr_unique_id = f"{self._config_entry.unique_id}_{self.location.id}_gas"
        self._attr_name = f"{self.location.provider} SmartHub Gas Monthly Usage - {self._config.get('account_id', 'Unknown')} {self.location.description}"

    @property
    def _gas(self) -> Dict[str, Any]:
        """Return the gas part of the coordinator data."""
        return ((self.coordinator.data or {}).get(self.location.id) or {}).get(GAS_SENSOR_KEY) or {}

    @property
    def native_value(self) -> Optional[float]:
        """Return the gas used in the latest billing period."""
        return self._gas.get("value")

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return additional state attributes."""
        attributes = {
            ATTR_ACCOUNT_ID: self._config.get("account_id"),
            ATTR_LOCATION_ID: self.location.id,
        }
        for key in (ATTR_LAST_READING_TIME, METER_NAME):
            if self._gas.get(key):
                attributes[key] = self._gas[key]
        return attributes
