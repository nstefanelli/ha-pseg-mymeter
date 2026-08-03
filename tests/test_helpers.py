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
        assert result.reason and "coarser" in result.reason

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
