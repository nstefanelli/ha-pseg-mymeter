"""Statistics shaping: the part that cannot be undone if it is wrong.

A misfiled external statistic is not editable. The only repair is to
delete the whole series, which takes every correct point with it. So
these tests pin the shape hard: the local-wall-time reinterpretation,
hour alignment, monotonic sums, no double counting across an overlapping
re-import, and the soft refusal of monthly-only data.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from functools import partial
from unittest.mock import patch

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    get_last_statistics,
    get_metadata,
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
    async_recorder_barrier,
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


def hourly(hour: int, value: float, day: int = 1, month: int = 6) -> UsageRead:
    """An hourly usage read at a local wall-clock hour."""
    return UsageRead(
        start_time=portal_dt(2025, month, day, hour),
        end_time=portal_dt(2025, month, day, hour) + timedelta(hours=1),
        consumption=value,
        unit_of_measurement="kWh",
    )


async def stored_starts(hass: HomeAssistant, statistic_id: str) -> list[datetime]:
    """Return the UTC start of every stored point, oldest first."""
    return [
        dt_util.utc_from_timestamp(start)
        for start, _ in await stored_sums(hass, statistic_id)
    ]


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

    def test_the_wall_clock_is_floored_before_the_zone_is_applied(
        self, hass: HomeAssistant, caplog
    ) -> None:
        """The *primary* floor, which the old assertion did not reach.

        Checking only `minute == 0` was satisfied by the secondary
        sub-hour-offset floor further down, so removing the wall-clock
        flooring left the test passing. That fallback logs a warning, and
        it is the absence of that warning which proves the primary floor
        did the work.
        """
        with caplog.at_level(logging.WARNING):
            result = portal_time_to_utc(
                portal_dt(2025, 6, 1, 5).replace(minute=37, second=12, microsecond=5)
            )

        # 05:00 local (EDT) is 09:00 UTC, minutes and seconds gone.
        assert result == datetime(2025, 6, 1, 9, tzinfo=timezone.utc)
        assert result.tzinfo is not None
        assert "sub-hour offset" not in caplog.text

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

    def test_spring_forward_loses_one_read_to_a_collision(
        self, hass: HomeAssistant, caplog
    ) -> None:
        """The measured DST behaviour, which the docstrings had backwards.

        02:00 does not exist on 9 March 2025 in New Jersey. `ZoneInfo`
        resolves it with the pre-transition offset, landing it on 03:00
        EDT -- the same instant as the real 03:00 read -- and the dedup
        then drops one. 24 portal reads become 23 points, and it is the
        *spring-forward* gap that causes it, not the fall-back repeat.
        """
        reads = [hourly(hour, 1.0, day=9, month=3) for hour in range(24)]
        with caplog.at_level(logging.WARNING):
            points = to_hourly_points(reads, "consumption")

        assert len(points) == 23
        assert "collapsed onto" in caplog.text
        assert "does not exist" in caplog.text
        # No two points share a bucket, and none is off the hour.
        starts = [start for start, _ in points]
        assert len(set(starts)) == len(starts)
        assert all(start.minute == 0 for start in starts)

    def test_fall_back_leaves_a_hole_rather_than_a_collision(
        self, hass: HomeAssistant
    ) -> None:
        """The repeated hour is unrepresentable, so its bucket stays empty.

        The portal encodes both occurrences of 01:00 identically, and no
        `fold` is ever set, so the first (still-DST) one always wins.
        01:00 EDT is 05:00 UTC; 01:00 EST is 06:00 UTC and gets nothing.
        """
        reads = [hourly(hour, 1.0, day=2, month=11) for hour in range(24)]
        starts = [start for start, _ in to_hourly_points(reads, "consumption")]

        assert datetime(2025, 11, 2, 5, tzinfo=timezone.utc) in starts
        assert datetime(2025, 11, 2, 6, tzinfo=timezone.utc) not in starts
        # Nothing collided, so all 24 reads survive as 24 points.
        assert len(starts) == 24


class TestRecorderBarrier:
    """Writes queue on the recorder thread; reads go via its executor.

    Nothing orders the two, so an import must force the writes it is
    about to read back to be committed first. `async_block_till_done()`
    alone does not do that: it returns immediately when the queue looks
    empty, which is also true of a task that has been dequeued and is
    still running. Measured, an import sits in that window about 30% of
    the time.
    """

    async def test_a_queued_write_is_visible_after_the_barrier(
        self, hass: HomeAssistant
    ) -> None:
        await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0)],
            cost_reads=None,
        )
        # Deliberately no `async_wait_recording_done()`.
        await async_recorder_barrier(hass)

        stored = await get_instance(hass).async_add_executor_job(
            get_last_statistics, hass, 1, ELECTRIC_ID, True, {"sum"}
        )
        assert stored.get(ELECTRIC_ID)

    async def test_the_barrier_submits_a_task_rather_than_only_waiting(
        self, hass: HomeAssistant
    ) -> None:
        """Pins *why* the barrier is not just `async_block_till_done()`.

        That method waits on `async_get_commit_future()`, which is `None`
        -- i.e. waiting is a no-op -- whenever the queue looks empty, and
        an already-dequeued, still-running import satisfies that. The fix
        is to submit a task of our own first: either it is still queued,
        so the wait is real, or it has been dequeued, which can only
        happen after everything ahead of it finished. Both give the
        ordering; dropping the submission gives neither.

        (The ~30% in-flight window itself is not asserted anywhere:
        asserting a race is not a test. The behavioural guarantee is
        `test_a_queued_write_is_visible_after_the_barrier` above.)
        """
        recorder = get_instance(hass)
        with patch.object(recorder, "async_clear_statistics") as clear:
            await async_recorder_barrier(hass)

        assert [call[0][0] for call in clear.call_args_list] == [[]]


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

    async def test_cost_metadata_carries_no_unit_and_no_unit_class(
        self, hass: HomeAssistant
    ) -> None:
        """Dollars are not a convertible unit (the opower cost shape).

        Untested until now: giving cost `unit_class="energy"` and kWh
        left the whole suite passing, while the recorder would then offer
        to convert a dollar series into Wh and the Energy dashboard would
        treat it as consumption.
        """
        await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0)],
            cost_reads=[
                CostRead(
                    start_time=portal_dt(2025, 6, day),
                    end_time=portal_dt(2025, 6, day + 1),
                    provided_cost=3.5,
                )
                for day in (1, 2)
            ],
        )
        await async_wait_recording_done(hass)

        metadata = await get_instance(hass).async_add_executor_job(
            partial(
                get_metadata, hass, statistic_ids={ELECTRIC_ID, ELECTRIC_COST_ID}
            )
        )

        cost = metadata[ELECTRIC_COST_ID][1]
        assert cost["unit_class"] is None
        assert cost["unit_of_measurement"] is None
        assert cost["has_sum"] is True

        # ...while consumption keeps the unit that makes it convertible.
        consumption = metadata[ELECTRIC_ID][1]
        assert consumption["unit_class"] == "energy"
        assert consumption["unit_of_measurement"] == "kWh"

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


class TestHourlyImport:
    """Hourly reads are the native shape of an external statistic."""

    async def test_hour_aligned_buckets_with_monotonic_sums(
        self, hass: HomeAssistant
    ) -> None:
        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[hourly(hour, 1.0 + hour) for hour in range(6)],
            cost_reads=None,
        )
        assert outcome.ok
        assert outcome.imported == 6

        rows = await stored_sums(hass, ELECTRIC_ID)
        # Local midnight through 05:00 in EDT is 04:00-09:00 UTC, one
        # bucket per hour with nothing collapsed or dropped.
        assert await stored_starts(hass, ELECTRIC_ID) == [
            datetime(2025, 6, 1, 4 + hour, tzinfo=timezone.utc) for hour in range(6)
        ]
        sums = [row[1] for row in rows]
        assert sums == [1.0, 3.0, 6.0, 10.0, 15.0, 21.0]
        assert sums == sorted(sums)

    async def test_hourly_reads_pass_the_spacing_guard(
        self, hass: HomeAssistant
    ) -> None:
        """1 h is well inside the 26 h limit; nothing changes for it."""
        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[hourly(0, 1.0), hourly(1, 2.0)],
            cost_reads=None,
        )
        assert outcome.ok


class TestRebuild:
    """Changing resolution must replace the series, not layer onto it."""

    async def test_daily_points_are_gone_and_hourly_ones_replace_them(
        self, hass: HomeAssistant
    ) -> None:
        """The failure this exists to prevent, stated as an assertion.

        Without the clear, sum continuity would skip every hourly point
        at or before the last daily one -- the switch would appear to do
        nothing, and then weld fine points onto coarse ones.
        """
        await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0), usage(3, 5.0)],
            cost_reads=None,
        )
        assert await stored_starts(hass, ELECTRIC_ID) == [
            datetime(2025, 6, day, 4, tzinfo=timezone.utc) for day in (1, 2, 3)
        ]

        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[hourly(hour, 0.5) for hour in range(6)],
            cost_reads=None,
            rebuild=True,
        )
        assert outcome.ok
        assert outcome.rebuilt == [ELECTRIC_ID]
        assert outcome.imported == 6

        starts = await stored_starts(hass, ELECTRIC_ID)
        # The 2 June and 3 June daily points are gone entirely, and the
        # 1 June bucket now holds an hour rather than a day.
        assert starts == [
            datetime(2025, 6, 1, 4 + hour, tzinfo=timezone.utc) for hour in range(6)
        ]
        sums = [row[1] for row in await stored_sums(hass, ELECTRIC_ID)]
        # Restarted from zero, because there is nothing left to resume.
        assert sums == [0.5, 1.0, 1.5, 2.0, 2.5, 3.0]

    async def test_rebuild_on_an_empty_statistic_is_just_a_first_import(
        self, hass: HomeAssistant
    ) -> None:
        """A fresh install must not be told its statistics were rebuilt."""
        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[hourly(0, 1.0), hourly(1, 2.0)],
            cost_reads=None,
            rebuild=True,
        )
        assert outcome.ok
        assert outcome.rebuilt == []
        assert outcome.imported == 2

    async def test_rebuild_is_idempotent(self, hass: HomeAssistant) -> None:
        """Safe to repeat: the portal can always be re-asked."""
        reads = [hourly(hour, 2.0) for hour in range(4)]
        await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0)],
            cost_reads=None,
        )
        # The setup import is only *queued* on the recorder; let it land
        # before the rebuild, so this test measures idempotence rather
        # than whether the rebuild's probe won a race.
        await async_wait_recording_done(hass)
        first = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=reads,
            cost_reads=None,
            rebuild=True,
        )
        after_first = await stored_sums(hass, ELECTRIC_ID)

        second = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=reads,
            cost_reads=None,
            rebuild=True,
        )
        assert first.imported == second.imported == 4
        assert await stored_sums(hass, ELECTRIC_ID) == after_first

    async def test_cost_is_rebuilt_alongside_usage(
        self, hass: HomeAssistant
    ) -> None:
        daily_cost = [
            CostRead(
                start_time=portal_dt(2025, 6, day),
                end_time=portal_dt(2025, 6, day + 1),
                provided_cost=3.0,
            )
            for day in (1, 2)
        ]
        await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0)],
            cost_reads=daily_cost,
        )
        # As above: let the queued setup import commit before rebuilding.
        await async_wait_recording_done(hass)

        hourly_cost = [
            CostRead(
                start_time=portal_dt(2025, 6, 1, hour),
                end_time=portal_dt(2025, 6, 1, hour + 1),
                provided_cost=0.25,
            )
            for hour in range(4)
        ]
        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[hourly(hour, 1.0) for hour in range(4)],
            cost_reads=hourly_cost,
            rebuild=True,
        )
        assert set(outcome.rebuilt) == {ELECTRIC_ID, ELECTRIC_COST_ID}
        assert [row[1] for row in await stored_sums(hass, ELECTRIC_COST_ID)] == [
            0.25,
            0.5,
            0.75,
            1.0,
        ]

    async def test_rebuild_sees_rows_that_are_still_queued(
        self, hass: HomeAssistant
    ) -> None:
        """The recorder-queue race, stated as an assertion.

        `async_add_external_statistics` only queues a task, while the
        `sum` probe reads through the recorder's DB executor -- the two
        are unordered. Deliberately *no* `async_wait_recording_done()`
        here: the rebuild must drain the queue itself. If it does not,
        the probe misses, the wipe is skipped, and the re-import restarts
        the running total at zero on top of the surviving rows.
        """
        await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0), usage(3, 5.0)],
            cost_reads=None,
        )

        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[hourly(hour, 0.5) for hour in range(4)],
            cost_reads=None,
            rebuild=True,
        )
        assert outcome.rebuilt == [ELECTRIC_ID]
        # Restarted from zero *and* nothing survived to sit under it.
        assert [row[1] for row in await stored_sums(hass, ELECTRIC_ID)] == [
            0.5,
            1.0,
            1.5,
            2.0,
        ]

    async def test_every_rewritten_id_is_cleared_even_when_the_probe_misses(
        self, hass: HomeAssistant
    ) -> None:
        """A missed probe must cost a redundant delete, not corruption.

        Clearing an id that holds nothing is a no-op; skipping a clear
        for an id that does hold something is a permanent sum
        discontinuity. So the wipe covers every id about to be rewritten,
        and the probe only decides what is *reported* as rebuilt.
        """
        with (
            patch(
                "custom_components.pseg_mymeter.statistics_import._async_last_stored",
                return_value=None,
            ),
            patch.object(get_instance(hass), "async_clear_statistics") as clear,
        ):
            outcome = await async_import_service(
                hass,
                service=SERVICE_ELECTRIC,
                meter=METER,
                usage_reads=[hourly(hour, 1.0) for hour in range(4)],
                cost_reads=[
                    CostRead(
                        start_time=portal_dt(2025, 6, 1, hour),
                        end_time=portal_dt(2025, 6, 1, hour + 1),
                        provided_cost=0.25,
                    )
                    for hour in range(4)
                ],
                rebuild=True,
            )

        # The first call is `async_recorder_barrier()`'s empty no-op
        # clear; the wipe itself is the second, and it covers both ids.
        assert [call[0][0] for call in clear.call_args_list] == [
            [],
            [ELECTRIC_ID, ELECTRIC_COST_ID],
        ]
        # Nothing was seen, so nothing is reported as rebuilt.
        assert outcome.rebuilt == []

    async def test_a_series_not_being_rewritten_is_never_cleared(
        self, hass: HomeAssistant
    ) -> None:
        """Clear and re-import are paired, or neither happens.

        Deleting a cost series that this poll is not going to rewrite --
        because cost import is off, or because the cost series failed the
        spacing guard -- would destroy data with nothing to replace it.
        """
        daily_cost = [
            CostRead(
                start_time=portal_dt(2025, 6, day),
                end_time=portal_dt(2025, 6, day + 1),
                provided_cost=3.0,
            )
            for day in (1, 2)
        ]
        await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[usage(1, 10.0), usage(2, 20.0)],
            cost_reads=daily_cost,
        )
        before = await stored_sums(hass, ELECTRIC_COST_ID)
        assert before

        outcome = await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter=METER,
            usage_reads=[hourly(hour, 1.0) for hour in range(4)],
            cost_reads=None,
            rebuild=True,
        )
        assert outcome.rebuilt == [ELECTRIC_ID]
        assert await stored_sums(hass, ELECTRIC_COST_ID) == before


class TestFailSoft:
    """None of these are integration faults, so none of them may raise."""

    async def test_monthly_gas_is_still_refused_during_a_rebuild(
        self, hass: HomeAssistant
    ) -> None:
        """Asking for hourly does not make PSE&G gas hourly.

        The guard measures what came back, so a rebuild triggered by
        switching to hourly must still skip monthly billing reads -- and
        must not clear the statistic on its way out, because it has
        nothing to put back.
        """
        daily = [
            UsageRead(
                start_time=portal_dt(2025, 6, day),
                end_time=portal_dt(2025, 6, day + 1),
                consumption=1.5,
                unit_of_measurement="CCF",
            )
            for day in (1, 2, 3)
        ]
        gas_id = f"pseg_mymeter:gas_{METER}_consumption"
        await async_import_service(
            hass, service=SERVICE_GAS, meter=METER, usage_reads=daily, cost_reads=None
        )
        before = await stored_sums(hass, gas_id)
        assert before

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
            hass,
            service=SERVICE_GAS,
            meter=METER,
            usage_reads=monthly,
            cost_reads=None,
            rebuild=True,
        )
        assert outcome.ok is False
        assert "monthly billing reads" in outcome.reason
        assert outcome.rebuilt == []
        assert await stored_sums(hass, gas_id) == before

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

    async def test_monthly_gas_with_an_off_cycle_pair_is_still_refused(
        self, hass: HomeAssistant
    ) -> None:
        """One tight pair must not buy a year of billing reads a pass.

        A meter swap (or an estimated read followed hours later by the
        actual one) gives an otherwise-monthly series a minimum gap of a
        few hours. The guard measures the median, so the series is still
        seen for what it is and nothing lands in an hourly bucket.
        """
        monthly = [
            UsageRead(
                start_time=portal_dt(2025, month, 1),
                end_time=portal_dt(2025, month + 1, 1),
                consumption=90.0,
                unit_of_measurement="CCF",
            )
            for month in range(1, 8)
        ]
        # The estimated-then-actual pair, six hours apart.
        monthly.append(
            UsageRead(
                start_time=portal_dt(2025, 4, 1, 6),
                end_time=portal_dt(2025, 5, 1),
                consumption=88.0,
                unit_of_measurement="CCF",
            )
        )

        outcome = await async_import_service(
            hass, service=SERVICE_GAS, meter=METER, usage_reads=monthly, cost_reads=None
        )
        assert outcome.ok is False
        assert "coarser" in outcome.reason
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
