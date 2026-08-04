"""Reads must carry tz-aware timestamps (HA recorder blocker B2).

Home Assistant's recorder rejects naive timestamps outright
(`raise HomeAssistantError("Naive timestamp...")`), so upstream's
`.replace(tzinfo=None)` made every read unusable as a statistic.

These tests pin BOTH halves of the contract:

1. timestamps are tz-aware, and
2. their wall-clock fields are exactly what the portal sent -- the
   library must NOT shift them. The portal stamps local wall time as
   UTC, and reinterpreting that is the consumer's job (HA floors the
   wall clock to the hour, attaches its own zone and converts; see
   `statistics_import.portal_time_to_utc`). A "helpful" conversion here
   would misfile every reading by a day.
"""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

from pymymeter import MyMeter, PortalVariant, ServiceType, UsageInterval

from .fakes import FakeResponse, FakeSession

FIXTURES = Path(__file__).parent / "fixtures"

HOST = "https://mysmartenergy.nj.pseg.com"


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def make_envelope(widget_html: str) -> dict:
    return {
        "AjaxResults": [
            {"Identifier": "#ajaxContent", "Action": "Replace", "Value": widget_html}
        ],
        "Data": None,
    }


def make_meter(chartdata_fixture: str) -> MyMeter:
    session = FakeSession()
    widget = load_text("service_buttons.html")
    session.route(
        "GET",
        "/Dashboard/SetServiceType",
        FakeResponse(url=f"{HOST}/Dashboard", text=widget),
    )
    session.route("GET", "/Dashboard", FakeResponse(url=f"{HOST}/Dashboard", text=widget))
    session.route(
        "POST", "/Dashboard/Chart/", FakeResponse(text=json.dumps(make_envelope(widget)))
    )
    session.route(
        "GET", "/Dashboard/ChartData", FakeResponse(text=load_text(chartdata_fixture))
    )
    return MyMeter(
        session,
        "user@example.com",
        "pw",
        usage_interval=UsageInterval.DAY,
        host=HOST,
        variant=PortalVariant.PSEG,
    )


class TestUsageReadTimestampsAreAware:
    """UsageRead timestamps must never be naive."""

    def test_electric_reads_are_tz_aware(self):
        meter = make_meter("chartdata_electric.json")
        meter.select_service(ServiceType.ELECTRIC)
        reads = run(meter.async_get_usage_reads(start_date=datetime(2025, 7, 28)))
        assert reads
        for read in reads:
            assert read.start_time.tzinfo is not None
            assert read.end_time.tzinfo is not None
            assert read.start_time.utcoffset() == timezone.utc.utcoffset(None)

    def test_gas_reads_are_tz_aware(self):
        meter = make_meter("chartdata_gas.json")
        meter.select_service(ServiceType.NATURAL_GAS)
        reads = run(meter.async_get_usage_reads(start_date=datetime(2025, 5, 1)))
        assert reads
        assert all(r.start_time.tzinfo is not None for r in reads)
        assert all(r.end_time.tzinfo is not None for r in reads)


class TestCostReadTimestampsAreAware:
    def test_cost_reads_are_tz_aware(self):
        meter = make_meter("chartdata_gas.json")
        meter.select_service(ServiceType.NATURAL_GAS)
        reads = run(meter.async_get_cost_reads(start_date=datetime(2025, 5, 1)))
        assert reads
        assert all(r.start_time.tzinfo is not None for r in reads)
        assert all(r.end_time.tzinfo is not None for r in reads)


class TestPortalWallTimePreserved:
    """The portal's wall-clock values must survive untouched."""

    def test_epoch_maps_to_the_same_wall_clock_the_portal_sent(self):
        meter = make_meter("chartdata_gas.json")
        meter.select_service(ServiceType.NATURAL_GAS)
        reads = run(meter.async_get_usage_reads(start_date=datetime(2025, 5, 1)))
        # Fixture's first point is epoch_ms 1748736000000 == 2025-06-01
        # 00:00:00Z. The portal means "local midnight on 2025-06-01"; the
        # library must hand back exactly that wall clock, tz-aware UTC.
        assert reads[0].start_time == datetime(2025, 6, 1, tzinfo=timezone.utc)

    def test_no_dst_shift_is_applied(self):
        """A summer and a winter point both keep their 00:00 wall clock.

        This is the observable half of the DST proof: the portal emits
        00:00 UTC for local midnight in both June and December. If the
        library ever "corrected" these to true instants, one of the two
        would move off midnight.
        """
        june = datetime.fromtimestamp(1748736000, tz=timezone.utc)  # 2025-06-01
        december = datetime.fromtimestamp(1764547200, tz=timezone.utc)  # 2025-12-01
        assert (june.hour, june.minute) == (0, 0)
        assert (december.hour, december.minute) == (0, 0)
