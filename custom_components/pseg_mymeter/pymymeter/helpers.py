"""Consumer-side guards for pymymeter reads.

Local addition (not upstream). The portal caps granularity at whatever
the meter actually records and silently ignores the requested interval:
PSE&G gas returns *monthly billing reads* even when daily data is asked
for. Filing a month's CCF into an hourly statistics bucket would corrupt
the Energy dashboard in a way that needs the whole statistic wiped to
undo, so the import path must measure the spacing it actually got rather
than trust the interval it asked for.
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


def min_read_spacing(reads: Iterable[Read]) -> Optional[timedelta]:
    """Return the smallest gap between consecutive reads.

    Accepts `UsageRead`/`CostRead` objects or bare datetimes, in any
    order. Returns None when there are fewer than two distinct points --
    with one point there is no measurable spacing, and the caller must
    decide for itself (refusing is the safe default).

    The *minimum* is deliberate: it answers "is any part of this series
    at least this fine-grained?", so a single tight pair cannot be hidden
    by an averaging over long gaps, and a uniformly coarse series is
    rejected on its own best case.
    """
    starts = _start_times(reads)
    if len(starts) < 2:
        return None
    gaps = [
        later - earlier
        for earlier, later in zip(starts, starts[1:])
        if later > earlier
    ]
    return min(gaps) if gaps else None


@dataclass(frozen=True)
class SpacingCheck:
    """Outcome of `check_import_spacing`.

    `reason` is None when `ok`, and otherwise a plain-English
    explanation suitable for surfacing on a diagnostic entity -- the
    integration must fail *soft* on monthly-only data (skip the import
    and say why) so that enabling a service before its daily feed exists
    starts working by itself the day the feed appears.
    """

    ok: bool
    min_spacing: Optional[timedelta]
    reason: Optional[str] = None


def check_import_spacing(
    reads: Iterable[Read],
    max_spacing: timedelta = MAX_STATISTICS_SPACING,
) -> SpacingCheck:
    """Decide whether a series is fine-grained enough to import.

    Rejects series whose points are spaced more coarsely than
    `max_spacing` (default 26 h), and series too short to measure.
    """
    reads = list(reads)
    if not reads:
        return SpacingCheck(ok=False, min_spacing=None, reason="no reads returned")

    spacing = min_read_spacing(reads)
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
            min_spacing=spacing,
            reason=(
                f"reads are spaced {spacing} apart, coarser than the "
                f"{max_spacing} limit (monthly billing reads, not daily data)"
            ),
        )
    return SpacingCheck(ok=True, min_spacing=spacing)
