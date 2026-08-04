"""Tests for the read-spacing guard (review finding B5).

Monthly gas billing reads must never enter hourly statistics: a whole
month's CCF would land in a single hourly bucket, and undoing that means
wiping the entire statistic. The guard measures the spacing actually
returned rather than trusting the interval that was requested.
"""

from datetime import datetime, timedelta, timezone

from pymymeter.const import CostRead, UsageRead
from pymymeter.helpers import (
    MAX_STATISTICS_SPACING,
    check_import_spacing,
    min_read_spacing,
    representative_read_spacing,
)


def usage_reads(starts: list[datetime]) -> list[UsageRead]:
    return [
        UsageRead(
            start_time=start,
            end_time=start + timedelta(days=1),
            consumption=1.0,
            unit_of_measurement="CCF",
        )
        for start in starts
    ]


def daily_series(days: int = 7) -> list[UsageRead]:
    base = datetime(2026, 7, 1, tzinfo=timezone.utc)
    return usage_reads([base + timedelta(days=offset) for offset in range(days)])


def monthly_series() -> list[UsageRead]:
    """The real shape PSE&G returns for gas today: billing reads."""
    return usage_reads(
        [
            datetime(2026, 3, 1, tzinfo=timezone.utc),
            datetime(2026, 4, 1, tzinfo=timezone.utc),
            datetime(2026, 5, 1, tzinfo=timezone.utc),
            datetime(2026, 6, 1, tzinfo=timezone.utc),
        ]
    )


class TestMinReadSpacing:
    def test_daily_series(self):
        assert min_read_spacing(daily_series()) == timedelta(days=1)

    def test_monthly_series(self):
        # April is the shortest month in the fixture, at 30 days -- still
        # an order of magnitude past the 26 h statistics limit.
        assert min_read_spacing(monthly_series()) == timedelta(days=30)

    def test_hourly_series(self):
        base = datetime(2026, 7, 1, tzinfo=timezone.utc)
        starts = [base + timedelta(hours=hour) for hour in range(5)]
        assert min_read_spacing(usage_reads(starts)) == timedelta(hours=1)

    def test_minimum_not_average(self):
        """One tight pair inside long gaps still reports the tight gap."""
        base = datetime(2026, 7, 1, tzinfo=timezone.utc)
        starts = [base, base + timedelta(days=30), base + timedelta(days=31)]
        assert min_read_spacing(usage_reads(starts)) == timedelta(days=1)

    def test_unordered_input_is_sorted(self):
        base = datetime(2026, 7, 1, tzinfo=timezone.utc)
        starts = [base + timedelta(days=2), base, base + timedelta(days=1)]
        assert min_read_spacing(usage_reads(starts)) == timedelta(days=1)

    def test_single_read_has_no_measurable_spacing(self):
        assert min_read_spacing(daily_series(days=1)) is None

    def test_empty(self):
        assert min_read_spacing([]) is None

    def test_duplicate_timestamps_ignored(self):
        base = datetime(2026, 7, 1, tzinfo=timezone.utc)
        starts = [base, base, base + timedelta(days=1)]
        assert min_read_spacing(usage_reads(starts)) == timedelta(days=1)

    def test_accepts_bare_datetimes(self):
        base = datetime(2026, 7, 1, tzinfo=timezone.utc)
        assert min_read_spacing([base, base + timedelta(hours=6)]) == timedelta(hours=6)

    def test_accepts_cost_reads(self):
        base = datetime(2026, 7, 1, tzinfo=timezone.utc)
        reads = [
            CostRead(start_time=base, end_time=base, provided_cost=1.0),
            CostRead(
                start_time=base + timedelta(days=1),
                end_time=base + timedelta(days=1),
                provided_cost=2.0,
            ),
        ]
        assert min_read_spacing(reads) == timedelta(days=1)


def monthly_series_with_an_off_cycle_pair() -> list[UsageRead]:
    """Monthly billing reads plus one same-day pair.

    A meter swap, or an estimated read followed hours later by the actual
    one, is enough to give a year of monthly reads a minimum gap of six
    hours -- which is how a month of CCF got past a minimum-gap guard and
    into a single hourly bucket.
    """
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    starts = [base + timedelta(days=30 * month) for month in range(13)]
    starts.append(starts[7] + timedelta(hours=6))
    return usage_reads(starts)


def hourly_series_with_one_outage() -> list[UsageRead]:
    """An hourly year with a single multi-day meter gap in it."""
    base = datetime(2026, 7, 1, tzinfo=timezone.utc)
    starts = [base + timedelta(hours=hour) for hour in range(200)]
    starts += [starts[-1] + timedelta(days=3) + timedelta(hours=hour) for hour in range(200)]
    return usage_reads(starts)


class TestRepresentativeReadSpacing:
    """The median is what the import guard measures."""

    def test_daily_series(self):
        assert representative_read_spacing(daily_series()) == timedelta(days=1)

    def test_monthly_series(self):
        assert representative_read_spacing(monthly_series()) == timedelta(days=31)

    def test_one_tight_pair_does_not_move_the_median(self):
        assert representative_read_spacing(
            monthly_series_with_an_off_cycle_pair()
        ) == timedelta(days=30)
        # ...while the minimum is exactly what that pair reports.
        assert min_read_spacing(monthly_series_with_an_off_cycle_pair()) == timedelta(
            hours=6
        )

    def test_one_outage_does_not_move_the_median(self):
        assert representative_read_spacing(hourly_series_with_one_outage()) == (
            timedelta(hours=1)
        )

    def test_even_gap_count_takes_the_lower_middle_gap(self):
        """Never invent a spacing that is nowhere in the data.

        Three daily reads with one day missing have gaps of 1 and 2 days.
        Averaging them to 36 h would refuse an ordinary daily series over
        a single portal hole; the lower middle gap is 1 day, which is
        what the series is.
        """
        base = datetime(2026, 7, 1, tzinfo=timezone.utc)
        starts = [base, base + timedelta(days=1), base + timedelta(days=3)]
        assert representative_read_spacing(usage_reads(starts)) == timedelta(days=1)
        assert check_import_spacing(usage_reads(starts)).ok is True

    def test_single_read_has_no_measurable_spacing(self):
        assert representative_read_spacing(daily_series(days=1)) is None

    def test_empty(self):
        assert representative_read_spacing([]) is None


class TestCheckImportSpacing:
    def test_daily_series_importable(self):
        result = check_import_spacing(daily_series())
        assert result.ok is True
        assert result.min_spacing == timedelta(days=1)
        assert result.reason is None

    def test_monthly_series_blocked_with_reason(self):
        result = check_import_spacing(monthly_series())
        assert result.ok is False
        assert result.min_spacing == timedelta(days=30)
        assert result.spacing == timedelta(days=31)
        assert result.reason and "coarser" in result.reason

    def test_monthly_series_with_an_off_cycle_pair_is_still_blocked(self):
        """The bug: one tight pair used to buy a whole year a free pass.

        A minimum-gap guard sees six hours here and lets thirteen monthly
        billing reads into hourly buckets -- up to 90 CCF each, and only
        repairable by wiping the entire statistic.
        """
        reads = monthly_series_with_an_off_cycle_pair()
        assert min_read_spacing(reads) == timedelta(hours=6)
        assert min_read_spacing(reads) < MAX_STATISTICS_SPACING

        result = check_import_spacing(reads)
        assert result.ok is False
        assert result.spacing == timedelta(days=30)
        assert result.reason and "coarser" in result.reason

    def test_hourly_series_with_one_outage_still_imports(self):
        """The other half: a maximum-gap guard would refuse this.

        A single multi-day meter gap inside an otherwise hourly year is
        precisely the series this integration exists to import.
        """
        reads = hourly_series_with_one_outage()
        assert max(
            later.start_time - earlier.start_time
            for earlier, later in zip(reads, reads[1:])
        ) > MAX_STATISTICS_SPACING

        result = check_import_spacing(reads)
        assert result.ok is True
        assert result.spacing == timedelta(hours=1)

    def test_daily_passes_the_26h_margin(self):
        """24 h reads must clear the limit even with DST/read-time slop."""
        base = datetime(2026, 7, 1, tzinfo=timezone.utc)
        starts = [
            base,
            base + timedelta(hours=25),
            base + timedelta(hours=25) + timedelta(days=1),
        ]
        assert MAX_STATISTICS_SPACING == timedelta(hours=26)
        assert check_import_spacing(usage_reads(starts)).ok is True

    def test_just_over_the_limit_blocked(self):
        base = datetime(2026, 7, 1, tzinfo=timezone.utc)
        starts = [base, base + timedelta(hours=27)]
        assert check_import_spacing(usage_reads(starts)).ok is False

    def test_empty_series_blocked(self):
        result = check_import_spacing([])
        assert result.ok is False
        assert result.reason == "no reads returned"

    def test_single_read_blocked(self):
        result = check_import_spacing(daily_series(days=1))
        assert result.ok is False
        assert result.reason and "cannot measure" in result.reason

    def test_custom_limit(self):
        result = check_import_spacing(daily_series(), max_spacing=timedelta(hours=2))
        assert result.ok is False
