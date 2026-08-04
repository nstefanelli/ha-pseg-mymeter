"""Consumer-side guards for pymymeter reads.

Local addition (not upstream). The portal caps granularity at whatever
the meter actually records and silently ignores the requested interval:
PSE&G gas returns *monthly billing reads* even when daily data is asked
for. Filing a month's CCF into an hourly statistics bucket would corrupt
the Energy dashboard in a way that needs the whole statistic wiped to
undo, so the import path must measure the spacing it actually got rather
than trust the interval it asked for.

The measurement is the **median** gap (`representative_read_spacing`).
Neither extreme works: the minimum lets a monthly series through on one
off-cycle pair, and the maximum rejects an hourly year over one outage.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Optional, Protocol, Union

# A series must be at least this fine-grained to be safe to import as
# statistics. Daily reads (24 h) pass with margin for DST and for the
# portal's slightly ragged read times; monthly reads (~28-31 days) do
# not, which is the point.
MAX_STATISTICS_SPACING = timedelta(hours=26)


class _HasStartTime(Protocol):
    """Anything with a `start_time`, i.e. UsageRead / CostRead."""

    start_time: datetime


Read = Union[_HasStartTime, datetime]


def _start_times(reads: Iterable[Read]) -> list[datetime]:
    """Normalize reads (or bare datetimes) to a sorted start-time list."""
    starts = [
        read if isinstance(read, datetime) else read.start_time for read in reads
    ]
    return sorted(starts)


def _gaps(reads: Iterable[Read]) -> list[timedelta]:
    """Positive gaps between consecutive reads, sorted ascending."""
    starts = _start_times(reads)
    return sorted(
        later - earlier
        for earlier, later in zip(starts, starts[1:])
        if later > earlier
    )


def min_read_spacing(reads: Iterable[Read]) -> Optional[timedelta]:
    """Return the smallest gap between consecutive reads.

    Accepts `UsageRead`/`CostRead` objects or bare datetimes, in any
    order. Returns None when there are fewer than two distinct points --
    with one point there is no measurable spacing, and the caller must
    decide for itself (refusing is the safe default).

    **This is not the import guard.** The minimum answers "is any part of
    this series at least this fine-grained?", which a single off-cycle
    pair in an otherwise monthly series answers "yes" to -- see
    `representative_read_spacing`. It is kept because it is the honest
    best case of a series and is worth reporting alongside the verdict.
    """
    gaps = _gaps(reads)
    return gaps[0] if gaps else None


def representative_read_spacing(reads: Iterable[Read]) -> Optional[timedelta]:
    """Return the MEDIAN gap between consecutive reads.

    This is what the import guard measures, and the choice of statistic
    is the whole point:

    - The **minimum** is what a monthly billing series with one off-cycle
      pair reports -- a meter swap, or an estimated read followed hours
      later by an actual one. That single tight pair let a year of
      monthly CCF through the guard and into hourly buckets.
    - The **maximum** would reject an otherwise-hourly year over a single
      outage or meter gap, which is exactly the series the integration
      exists to import.

    The median is unmoved by a handful of outliers in either direction
    and reports what the series actually is. Returns None when there are
    fewer than two distinct points.

    On an even number of gaps this takes the **lower** of the two middle
    ones (`statistics.median_low`) rather than averaging them. That
    matters on short series, which is where an average invents a spacing
    that is in the data nowhere: three daily reads with one day missing
    have gaps of 1 and 2 days, and averaging them to 36 h would refuse a
    perfectly ordinary daily series over a single portal hole. A series
    whose gaps are half fine and half coarse is not a billing series.
    """
    gaps = _gaps(reads)
    if not gaps:
        return None
    return gaps[(len(gaps) - 1) // 2]


@dataclass(frozen=True)
class SpacingCheck:
    """Outcome of `check_import_spacing`.

    `spacing` is the median gap, which is what the verdict was reached
    on; `min_spacing` is the series' best case, reported alongside it
    because it is what distinguishes "monthly" from "monthly with a
    meter swap in it" when reading a diagnostic entity.

    `reason` is None when `ok`, and otherwise a plain-English
    explanation suitable for surfacing on a diagnostic entity -- the
    integration must fail *soft* on monthly-only data (skip the import
    and say why) so that enabling a service before its daily feed exists
    starts working by itself the day the feed appears.
    """

    ok: bool
    min_spacing: Optional[timedelta]
    reason: Optional[str] = None
    spacing: Optional[timedelta] = None


def check_import_spacing(
    reads: Iterable[Read],
    max_spacing: timedelta = MAX_STATISTICS_SPACING,
) -> SpacingCheck:
    """Decide whether a series is fine-grained enough to import.

    Rejects series whose points are *typically* spaced more coarsely
    than `max_spacing` (default 26 h), and series too short to measure.

    The verdict is taken on the median gap, not the minimum: a monthly
    billing series that happens to contain one off-cycle pair (a meter
    swap, or an estimated read followed hours later by the actual one)
    has a minimum gap of a few hours and would otherwise pass, dumping a
    month of CCF into single hourly buckets. Nor the maximum, which
    would reject an otherwise-hourly year over one outage.

    KNOWN LIMITATION — this guard is not airtight. Any central measure
    is defeated by a series that is *half* fine and *half* coarse: 12
    monthly gas reads plus 24 hourly ones (the shape the day a daily
    feed switches on) gives a median of 1 h, so the whole series is
    admitted and the 12 monthly points each land a month of CCF in one
    hourly bucket. Verified end to end. Not a regression — the previous
    minimum-gap rule admitted it too — and unreachable while gas stays
    monthly-only, but the honest fix is per-point filtering rather than
    one verdict for the whole series.
    """
    reads = list(reads)
    if not reads:
        return SpacingCheck(ok=False, min_spacing=None, reason="no reads returned")

    spacing = representative_read_spacing(reads)
    smallest = min_read_spacing(reads)
    if spacing is None:
        return SpacingCheck(
            ok=False,
            min_spacing=None,
            reason=(
                f"only {len(reads)} read(s) returned; cannot measure point spacing"
            ),
        )
    if spacing > max_spacing:
        return SpacingCheck(
            ok=False,
            min_spacing=smallest,
            spacing=spacing,
            reason=(
                f"reads are typically spaced {spacing} apart, coarser than the "
                f"{max_spacing} limit (monthly billing reads, not daily data)"
            ),
        )
    return SpacingCheck(ok=True, min_spacing=smallest, spacing=spacing)
