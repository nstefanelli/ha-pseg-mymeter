"""Statistics shaping: the part that cannot be undone if it is wrong.

A misfiled external statistic is not editable. The only repair is to
delete the whole series, which takes every correct point with it. So
these tests pin the shape hard: the local-wall-time reinterpretation,
hour alignment, monotonic sums, no double counting across an overlapping
re-import, and the soft refusal of monthly-only data.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    statistics_during_period,
    valid_statistic_id,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.pseg_mymeter.const import SERVICE_ELECTRIC, SERVICE_GAS
from custom_components.pseg_mymeter.pymymeter.const import CostRead, UsageRead
from custom_components.pseg_mymeter.statistics_import import (
    async_import_service,
    build_statistic_id,
    extract_meter_number,
    portal_time_to_utc,
    to_hourly_points,
)

METER = "000000012345"
ELECTRIC_ID = f"pseg_mymeter:electric_{METER}_consumption"
ELECTRIC_COST_ID = f"pseg_mymeter:electric_{METER}_cost"


def portal_dt(*args: int) -> datetime:
    """A portal timestamp: local wall time stamped as UTC."""
    return datetime(*args, tzinfo=timezone.utc)


def usage(day: int, value: float, month: int = 6, year: int = 2025) -> UsageRead:
    """A daily usage read at local midnight, as the portal sends it."""
    return UsageRead(
        start_time=portal_dt(year, month, day),
        end_time=portal_dt(year, month, day) + timedelta(days=1),
        consumption=value,
        unit_of_measurement="kWh",
    )


async def stored_sums(hass: HomeAssistant, statistic_id: str) -> list[tuple[float, float]]:
    """Return [(start_ts, sum)] for a statistic, oldest first.

    `async_wait_recording_done` rather than a bare `async_block_till_done`:
    the import is queued on the recorder thread, and reading before it
    has committed makes these tests flaky rather than wrong.
    """
    await async_wait_recording_done(hass)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum", "state"},
    )
    return [(row["start"], row["sum"]) for row in stats.get(statistic_id, [])]


class TestStatisticIds:
    """Ids must be stable, meter-scoped and acceptable to the recorder."""

    def test_shape(self) -> None:
        assert (
            build_statistic_id(SERVICE_ELECTRIC, METER, "consumption") == ELECTRIC_ID
        )
        assert valid_statistic_id(ELECTRIC_ID)

    def test_gas_and_cost(self) -> None:
        gas_cost = build_statistic_id(SERVICE_GAS, METER, "cost")
        assert gas_cost == f"pseg_mymeter:gas_{METER}_cost"
        assert valid_statistic_id(gas_cost)

    @pytest.mark.parametrize(
        "meter",
        ["000-000-098765", "  0000000987  ", "Meter/000000098765", "AB-12-3456"],
    )
    def test_awkward_meter_numbers_stay_valid(self, meter: str) -> None:
        """No `__`, no leading/trailing `_` -- the recorder rejects both."""
        statistic_id = build_statistic_id(SERVICE_ELECTRIC, meter, "consumption")
        assert valid_statistic_id(statistic_id), statistic_id
        assert "__" not in statistic_id

    def test_id_that_cannot_be_salvaged_is_refused_loudly(self) -> None:
        """Better a named failure than a recorder traceback."""
        with pytest.raises(HomeAssistantError):
            build_statistic_id("", "---", "")

    def test_meter_number_extraction(self) -> None:
        assert (
            extract_meter_number("Meter #000000098765 (Residential Service (RS))")
            == "000000098765"
        )
        assert extract_meter_number("000000012345 (PGBRSGH)") == "000000012345"
        assert extract_meter_number("Temperature") is None
        assert extract_meter_number(None) is None


class TestTimestampConversion:
    """The single most expensive thing to get wrong in this integration."""

    def test_local_midnight_is_not_utc_midnight(self, hass: HomeAssistant) -> None:
        """00:00 from the portal means 00:00 *in New Jersey*.

        Treating the epoch as a true instant would file this at 00:00
        UTC, i.e. 20:00 the previous local day -- every reading off by a
        day, permanently.
        """
        result = portal_time_to_utc(portal_dt(2025, 6, 1))
        assert result == datetime(2025, 6, 1, 4, tzinfo=timezone.utc)  # EDT, UTC-4

    def test_dst_offset_differs_across_the_year(self, hass: HomeAssistant) -> None:
        """The DST proof, applied.

        Both portal points sit at 00:00 UTC. If they were true instants
        the conversion would be a no-op and both would stay at 00:00. As
        local wall times they land four and five hours out respectively,
        which is exactly what makes them the same local midnight.
        """
        june = portal_time_to_utc(portal_dt(2025, 6, 1))
        december = portal_time_to_utc(portal_dt(2025, 12, 1))
        assert june.hour == 4
        assert december.hour == 5

    def test_result_is_aware_and_hour_aligned(self, hass: HomeAssistant) -> None:
        result = portal_time_to_utc(
            portal_dt(2025, 6, 1).replace(minute=37, second=12, microsecond=5)
        )
        assert result.tzinfo is not None
        assert (result.minute, result.second, result.microsecond) == (0, 0, 0)

    def test_ambiguous_local_time_resolves_deterministically(
        self, hass: HomeAssistant
    ) -> None:
        """01:00 on the fall-back day happens twice; pick one and stick.

        The portal cannot distinguish the two occurrences either, so the
        requirement is only that this never raises and never wanders.
        """
        ambiguous = portal_time_to_utc(portal_dt(2025, 11, 2, 1))
        assert ambiguous == portal_time_to_utc(portal_dt(2025, 11, 2, 1))
        assert ambiguous.tzinfo is not None
        assert ambiguous.minute == 0

    def test_nonexistent_local_time_does_not_crash(
        self, hass: HomeAssistant
    ) -> None:
        """02:00 on the spring-forward day does not exist in New Jersey."""
        result = portal_time_to_utc(portal_dt(2025, 3, 9, 2))
        assert result.tzinfo is not None
        assert result.minute == 0
        # Normalized forward into the hour that does exist.
        assert result == datetime(2025, 3, 9, 7, tzinfo=timezone.utc)

    def test_duplicate_hours_collapse(self, hass: HomeAssistant) -> None:
        reads = [usage(1, 10.0), usage(1, 12.0), usage(2, 5.0)]
        points = to_hourly_points(reads, "consumption")
        assert len(points) == 3 - 1
        assert points[0][1] == 12.0
        assert points == sorted(points)


class TestImport:
    """End-to-end shaping through the real recorder."""

    async def test_first_import_writes_monotonic_sums(
        self, hass: HomeAssistant
    ) -> None:
        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0), usage(3, 5.0)],
            cost_reads=None,
        )
        assert outcome.ok
        assert outcome.imported == 3

        rows = await stored_sums(hass, ELECTRIC_ID)
        assert [row[1] for row in rows] == [10.0, 30.0, 35.0]
        # Every row is at local midnight, i.e. 04:00 UTC in EDT.
        assert [
            dt_util.utc_from_timestamp(row[0]).hour for row in rows
        ] == [4, 4, 4]

    async def test_overlapping_reimport_does_not_double_count(
        self, hass: HomeAssistant
    ) -> None:
        """The failure mode this guards: a permanent cliff in the sums."""
        await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0)],
            cost_reads=None,
        )
        await stored_sums(hass, ELECTRIC_ID)

        # The next poll re-asks for an overlapping window, as it always
        # does: two points already stored, one new.
        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0), usage(3, 5.0)],
            cost_reads=None,
        )
        assert outcome.imported == 1

        rows = await stored_sums(hass, ELECTRIC_ID)
        assert [row[1] for row in rows] == [10.0, 30.0, 35.0]
        # The running total resumed from 30, it did not restart at 0.
        assert rows[-1][1] == 35.0

    async def test_latest_reports_the_newest_point_even_when_nothing_is_new(
        self, hass: HomeAssistant
    ) -> None:
        """Freshness must not go blank in the healthy steady state."""
        reads = [usage(1, 10.0), usage(2, 20.0)]
        await async_import_service(
            hass, service=SERVICE_ELECTRIC, meter=METER, usage_reads=reads, cost_reads=None
        )
        await stored_sums(hass, ELECTRIC_ID)

        outcome = await async_import_service(
            hass, service=SERVICE_ELECTRIC, meter=METER, usage_reads=reads, cost_reads=None
        )
        assert outcome.imported == 0
        assert outcome.latest == datetime(2025, 6, 2, 4, tzinfo=timezone.utc)

    async def test_cost_series_is_separate(self, hass: HomeAssistant) -> None:
        cost_reads = [
            CostRead(
                start_time=portal_dt(2025, 6, 1),
                end_time=portal_dt(2025, 6, 2),
                provided_cost=3.5,
            ),
            CostRead(
                start_time=portal_dt(2025, 6, 2),
                end_time=portal_dt(2025, 6, 3),
                provided_cost=4.25,
            ),
        ]
        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0)],
            cost_reads=cost_reads,
        )
        assert outcome.ok
        assert set(outcome.statistic_ids) == {ELECTRIC_ID, ELECTRIC_COST_ID}
        assert [row[1] for row in await stored_sums(hass, ELECTRIC_COST_ID)] == [
            3.5,
            7.75,
        ]


class TestFailSoft:
    """None of these are integration faults, so none of them may raise."""

    async def test_monthly_gas_is_skipped_with_a_stated_reason(
        self, hass: HomeAssistant
    ) -> None:
        """Enabling gas early must be harmless and self-healing."""
        monthly = [
            UsageRead(
                start_time=portal_dt(2025, month, 1),
                end_time=portal_dt(2025, month + 1, 1),
                consumption=24.0,
                unit_of_measurement="CCF",
            )
            for month in (3, 4, 5)
        ]
        outcome = await async_import_service(
            hass, service=SERVICE_GAS, meter=METER, usage_reads=monthly, cost_reads=None
        )
        assert outcome.ok is False
        assert outcome.reason is not None
        assert "monthly billing reads" in outcome.reason
        assert outcome.imported == 0
        assert await stored_sums(hass, f"pseg_mymeter:gas_{METER}_consumption") == []

    async def test_daily_gas_imports_once_the_feed_appears(
        self, hass: HomeAssistant
    ) -> None:
        """The same configuration starts working with no user action."""
        daily = [
            UsageRead(
                start_time=portal_dt(2025, 6, day),
                end_time=portal_dt(2025, 6, day + 1),
                consumption=1.5,
                unit_of_measurement="CCF",
            )
            for day in (1, 2, 3)
        ]
        outcome = await async_import_service(
            hass, service=SERVICE_GAS, meter=METER, usage_reads=daily, cost_reads=None
        )
        assert outcome.ok
        assert [
            row[1] for row in await stored_sums(hass, f"pseg_mymeter:gas_{METER}_consumption")
        ] == [1.5, 3.0, 4.5]

    async def test_empty_reads_are_not_an_error(self, hass: HomeAssistant) -> None:
        outcome = await async_import_service(
            hass, service=SERVICE_ELECTRIC, meter=METER, usage_reads=[], cost_reads=None
        )
        assert outcome.ok is False
        assert outcome.reason == "the portal returned no reads"

    async def test_single_read_cannot_be_measured_so_is_refused(
        self, hass: HomeAssistant
    ) -> None:
        """One point has no measurable spacing; refusing is the safe call."""
        outcome = await async_import_service(
            hass,
            service=SERVICE_GAS,
            meter=METER,
            usage_reads=[usage(1, 10.0)],
            cost_reads=None,
        )
        assert outcome.ok is False
        assert "cannot measure point spacing" in outcome.reason

    async def test_missing_meter_number_is_refused_softly(
        self, hass: HomeAssistant
    ) -> None:
        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=None,
            usage_reads=[usage(1, 10.0), usage(2, 20.0)],
            cost_reads=None,
        )
        assert outcome.ok is False
        assert "meter number" in outcome.reason

    async def test_monthly_cost_does_not_block_daily_usage(
        self, hass: HomeAssistant
    ) -> None:
        """A coarse cost series is skipped on its own, not as a whole."""
        monthly_cost = [
            CostRead(
                start_time=portal_dt(2025, month, 1),
                end_time=portal_dt(2025, month + 1, 1),
                provided_cost=90.0,
            )
            for month in (4, 5, 6)
        ]
        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0)],
            cost_reads=monthly_cost,
        )
        assert outcome.ok
        assert outcome.statistic_ids == [ELECTRIC_ID]
        assert await stored_sums(hass, ELECTRIC_COST_ID) == []
