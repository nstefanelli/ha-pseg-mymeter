"""Contants for pymymeter."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum


@dataclass
class UsageRead:
    """Power Usage Data.

    `start_time`/`end_time` are **tz-aware UTC datetimes carrying local
    wall time** -- the portal stamps local midnight as 00:00 UTC (proven
    by a DST cross-check, see the pymymeter module docstring). Consumers
    must reinterpret them as local time, not as true instants -- in HA,
    by flooring the wall clock to the hour and attaching the local zone
    (`statistics_import.portal_time_to_utc`), NOT with
    `dt_util.start_of_local_day()`, which would collapse a day of hourly
    reads into one bucket. They are never naive: HA's recorder rejects
    naive timestamps outright.
    """

    start_time: datetime
    end_time: datetime
    consumption: float
    unit_of_measurement: str


@dataclass
class Service:
    """A service (fuel) available on the account.

    Dual-fuel accounts (e.g. PSEG NJ electric + gas) expose multiple
    services behind one login. `service_type` is the value used with
    /Dashboard/SetServiceType?ServiceType=N (scraped live from the
    `setServiceTypeChartButton` `data-value` attributes, 2026-08-03).
    `active` marks the service the dashboard is currently showing.
    """

    service_type: str
    label: str
    active: bool = False


@dataclass
class CostRead:
    """Cost Usage Data.

    Same timestamp semantics as :class:`UsageRead`: tz-aware UTC
    carrying local wall time.
    """

    start_time: datetime
    end_time: datetime
    provided_cost: float


class UsageInterval(StrEnum):
    """Options for data interval."""

    MINUTE15 = "3"
    MINUTE30 = "4"
    HOUR = "5"
    DAY = "6"
    WEEK = "8"
    MONTH = "9"
    BILL = "7"

    def to_timedelta(self) -> timedelta:
        """Convert the interval to a timedelta object."""
        time_intervals = {
            UsageInterval.MINUTE15: timedelta(minutes=15),
            UsageInterval.MINUTE30: timedelta(minutes=30),
            UsageInterval.HOUR: timedelta(hours=1),
            UsageInterval.DAY: timedelta(days=1),
            UsageInterval.WEEK: timedelta(weeks=1),
            UsageInterval.MONTH: timedelta(days=30),
            UsageInterval.BILL: timedelta(days=30),
        }
        return time_intervals[self]


class UsageType(StrEnum):
    """Options for usage type."""

    COST = "3"
    CONSUMPTION = "1"


class ServiceType(StrEnum):
    """Dashboard service selector values (dual-fuel accounts).

    Live-verified against mysmartenergy.nj.pseg.com (2026-08-03): the
    service switcher navigates to
    /Dashboard/SetServiceType?ServiceType=<value> with these values from
    the `setServiceTypeChartButton` `data-value` attributes.
    """

    ELECTRIC = "1"
    NATURAL_GAS = "4"
    BILLING = "23"


# ChartData series carry no explicit unit; it follows from the service.
SERVICE_UNITS = {
    ServiceType.ELECTRIC: "kWh",
    ServiceType.NATURAL_GAS: "CCF",
}


class PortalVariant(StrEnum):
    """Which data-fetch contract the portal speaks.

    MYMETER keeps the upstream behavior (chart-state scraping as used by
    e.g. LG&E/KU). PSEG is the contract verified live against PSEG NJ
    MySmartEnergy on 2026-08-03: SetServiceType service switching, the
    corrected /Dashboard/Chart/ form, and named-meter-series selection
    from /Dashboard/ChartData.
    """

    MYMETER = "mymeter"
    PSEG = "pseg"
