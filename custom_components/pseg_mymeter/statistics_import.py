"""Turn portal reads into Home Assistant long-term statistics.

This is the part of the integration that is expensive to get wrong: a
misfiled statistic cannot be edited, only wiped, and wiping takes the
whole series with it. Three invariants are enforced here.

1. **The portal's epochs are local wall time stamped as UTC.** Proven by
   a DST cross-check against the live portal (2026-08-03): a June point
   and a December point both land on exactly 00:00 UTC. If they were
   true instants at local midnight, they would differ by an hour across
   the DST boundary (04:00 UTC in EDT vs 05:00 UTC in EST). They do not.
   So a read's tz-aware UTC datetime is stripped back to naive
   wall-clock fields, re-interpreted in Home Assistant's own time zone,
   and only then converted to UTC. `dt_util.utc_from_timestamp()` on the
   raw epoch would misfile every reading by a day.
2. **Sums are continuous.** The recorder stores a running total, not a
   per-bucket value, so every import must resume from the sum of the
   last stored point and skip anything at or before it. Re-importing an
   overlapping window with the sum restarted at zero would leave a
   permanent cliff in the Energy dashboard.
3. **Coarse series are refused, softly.** PSE&G gas returns monthly
   billing reads whatever interval is requested; a month of CCF in one
   hourly bucket is exactly the unfixable corruption above. The spacing
   guard skips the import and reports why, so enabling gas before its
   daily feed exists is harmless and starts working by itself. Asking the
   portal for hourly data does not change this: the guard measures the
   spacing it actually got, never the spacing it asked for.

Invariant 2 is also what makes a **resolution change** need special
handling rather than none. Switching from daily to hourly reads leaves
the stored series untouched -- every returned point at or before the last
stored timestamp is skipped, so the switch would silently do nothing at
all until the next new day, and then weld fine points onto a year of
coarse ones inside one statistic. `rebuild=True` is the answer: clear the
statistic ids this integration owns for the service, then re-import the
whole lookback window from a zeroed sum. The source data is always
re-fetchable from the portal, so it is safe to repeat.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    valid_statistic_id,
)
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

from .const import (
    DOMAIN,
    MAX_STATISTICS_SPACING_HOURS,
    SERVICE_ELECTRIC,
    STAT_KIND_CONSUMPTION,
    STAT_KIND_COST,
)
from .pymymeter.helpers import check_import_spacing

_LOGGER = logging.getLogger(__name__)

MAX_STATISTICS_SPACING = timedelta(hours=MAX_STATISTICS_SPACING_HOURS)

# A meter/account number inside a portal series name, e.g.
# "Meter #000000098765 (Residential Service (RS))" or
# "000000012345 (PGBRSGH)".
_METER_NUMBER_RE = re.compile(r"\d{6,}")

# Anything outside the statistic-id alphabet.
_ILLEGAL_ID_CHARS_RE = re.compile(r"[^a-z0-9]+")


def extract_meter_number(series_name: str | None) -> str | None:
    """Pull the meter/account number out of a portal series name.

    The number goes into the statistic id so that a meter swap starts a
    new series instead of silently welding a new meter's readings onto
    the old meter's running total. Returns None when the series carries
    no number, which the caller must treat as "cannot import safely".
    """
    if not series_name:
        return None
    match = _METER_NUMBER_RE.search(series_name)
    return match.group(0) if match else None


def _sanitize(part: str) -> str:
    """Reduce a fragment to the statistic-id alphabet.

    `VALID_STATISTIC_ID` rejects `__` anywhere and a leading or trailing
    `_` in either half, so runs of illegal characters collapse to a
    single underscore and the edges are trimmed.
    """
    return _ILLEGAL_ID_CHARS_RE.sub("_", part.lower()).strip("_")


def build_statistic_id(service: str, meter: str, kind: str) -> str:
    """Build `pseg_mymeter:<service>_<meter>_<kind>`.

    Raises `HomeAssistantError` rather than handing the recorder an id
    it will reject -- an invalid id is a bug in the inputs, and failing
    here names the offending id instead of burying it in a recorder
    traceback.
    """
    object_id = "_".join(
        piece for piece in (_sanitize(service), _sanitize(meter), _sanitize(kind)) if piece
    )
    statistic_id = f"{DOMAIN}:{object_id}"
    if not valid_statistic_id(statistic_id):
        raise HomeAssistantError(f"Refusing to use invalid statistic_id {statistic_id}")
    return statistic_id


def portal_time_to_utc(portal_time: datetime) -> datetime:
    """Reinterpret a portal timestamp as local wall time; return UTC.

    The library hands back tz-aware UTC datetimes that *carry* local wall
    time (see the module docstring). The wall-clock fields are therefore
    the real signal: strip the tzinfo, floor to the hour (statistics rows
    must be hour-aligned), attach Home Assistant's own zone, and convert.

    Both DST edge cases are handled rather than left to blow up, and both
    lose a little data. Measured, not theorised; roughly 1 kWh a year, so
    the conversion is deliberately NOT redesigned around them.

    - **Nonexistent** local times, the spring-forward gap. `ZoneInfo`
      resolves 02:00 using the pre-transition offset, which lands on
      03:00 -- the same instant as the real 03:00 read. The substitution
      is logged here, and `to_hourly_points` then drops one of the two
      colliding reads. This is where the loss happens: 24 portal reads on
      the spring-forward day become 23 points.
    - **Ambiguous** local times, the fall-back repeat. 01:00 happens
      twice and the portal sends the same encoding for both, so the
      second occurrence is unrepresentable. No `fold` is set anywhere,
      which means the default `fold=0` applies and the first (still-DST)
      occurrence always wins -- deterministic, but by inheritance rather
      than by choice. The consequence is a **hole**: the 01:00 EST bucket
      gets no data at all, and if the portal does send both reads they
      collide and one is dropped.
    """
    wall = portal_time.replace(tzinfo=None, minute=0, second=0, microsecond=0)
    zone = dt_util.DEFAULT_TIME_ZONE
    local = wall.replace(tzinfo=zone)

    if local.replace(fold=1).utcoffset() != local.utcoffset():
        _LOGGER.debug(
            "Portal timestamp %s is an ambiguous local time (DST fall-back); "
            "using the first occurrence",
            wall,
        )

    as_utc = dt_util.as_utc(local)
    if as_utc.astimezone(zone).replace(tzinfo=None) != wall:
        _LOGGER.warning(
            "Portal timestamp %s does not exist in %s (DST spring-forward gap); "
            "filing it at %s instead",
            wall,
            zone,
            as_utc,
        )

    if as_utc.minute or as_utc.second or as_utc.microsecond:
        # Only reachable in a zone with a sub-hour UTC offset. The
        # recorder requires hour-aligned rows, so floor rather than
        # raise -- losing the offset minutes beats losing the import.
        _LOGGER.warning(
            "Local zone %s has a sub-hour offset; flooring %s to the hour",
            zone,
            as_utc,
        )
        as_utc = as_utc.replace(minute=0, second=0, microsecond=0)
    return as_utc


def to_hourly_points(reads: Iterable[Any], value_attr: str) -> list[tuple[datetime, float]]:
    """Convert reads to sorted, de-duplicated (utc_start, value) points.

    De-duplication keeps the last value for a given hour, because
    emitting both would make the recorder's upsert order decide the sum.

    A collapse is real data loss and is logged at WARNING. Measured, the
    case that actually fires is the **spring-forward** gap, not the
    fall-back repeat: the nonexistent 02:00 normalises onto 03:00 and
    collides with the real 03:00 read, so 24 portal reads become 23
    points. (Fall-back loses data the other way, as a hole rather than a
    collision -- see `portal_time_to_utc`.) About 1 kWh a year either
    way, which is why nothing more elaborate is done about it.
    """
    collapsed: dict[datetime, float] = {}
    for read in reads:
        start = portal_time_to_utc(read.start_time)
        if start in collapsed:
            _LOGGER.warning(
                "Two reads collapsed onto %s (DST transition or a duplicate "
                "portal read); keeping the later value %s and dropping %s",
                start,
                getattr(read, value_attr),
                collapsed[start],
            )
        collapsed[start] = float(getattr(read, value_attr))
    return sorted(collapsed.items())


@dataclass
class SeriesImport:
    """What one statistic id got out of one poll."""

    statistic_id: str
    imported: int = 0
    skipped: int = 0
    # Newest point the portal *returned*, imported or not. Deliberately
    # not "newest point imported": in the steady state every returned
    # point is already stored, and a freshness signal that goes blank
    # exactly when the pipeline is healthy is worse than useless -- the
    # staleness alarm hangs off this.
    latest: datetime | None = None


@dataclass
class ImportOutcome:
    """The result of importing one service, for the diagnostic sensors."""

    ok: bool
    reason: str | None = None
    series: list[SeriesImport] = field(default_factory=list)
    # Statistic ids that were wiped and rewritten by a resolution change.
    # Empty on every ordinary poll, and empty on a rebuild that found
    # nothing stored -- a first import is not a rebuild, and saying so
    # would be alarming nonsense on a fresh install.
    rebuilt: list[str] = field(default_factory=list)

    @property
    def imported(self) -> int:
        """Total rows handed to the recorder."""
        return sum(entry.imported for entry in self.series)

    @property
    def latest(self) -> datetime | None:
        """Newest data point seen across this service's statistics."""
        candidates = [entry.latest for entry in self.series if entry.latest]
        return max(candidates) if candidates else None

    @property
    def statistic_ids(self) -> list[str]:
        """Statistic ids touched, for diagnostics."""
        return [entry.statistic_id for entry in self.series]


def _metadata(statistic_id: str, name: str, service: str, kind: str) -> StatisticMetaData:
    """Build the current-shape metadata for one statistic.

    `has_mean` is deliberately absent: it is deprecated and scheduled for
    removal, and `mean_type` supersedes it. Cost takes the opower shape
    (no unit, no unit class) because dollars are not a convertible unit.
    """
    if kind == STAT_KIND_COST:
        unit_class: str | None = None
        unit: str | None = None
    elif service == SERVICE_ELECTRIC:
        unit_class = EnergyConverter.UNIT_CLASS
        unit = UnitOfEnergy.KILO_WATT_HOUR
    else:
        unit_class = VolumeConverter.UNIT_CLASS
        unit = UnitOfVolume.CENTUM_CUBIC_FEET
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=name,
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=unit_class,
        unit_of_measurement=unit,
    )


async def async_recorder_barrier(hass: HomeAssistant) -> None:
    """Block until every statistics write submitted so far is committed.

    Needed because writes and reads take different routes into the same
    database: `async_add_external_statistics` queues a task for the
    recorder thread, while `get_last_statistics` runs on the recorder's
    DB *executor*. Nothing orders the two, so a read can miss rows that
    are already on their way in.

    `Recorder.async_block_till_done()` is not enough on its own. It
    returns immediately when the queue looks empty -- which is also true
    of a task that has been dequeued and is *still running* on the
    recorder thread. Measured on this suite, an import sits in that
    window about 30% of the time, so the barrier did nothing precisely
    when it was needed.

    Submitting our own task first closes it, and the reason is the
    recorder's single-threaded FIFO loop rather than the queue depth as
    such. Whichever way the interleaving falls, the earlier write is
    committed by the time this returns:

    - our task is still queued, so `async_block_till_done()` sees work
      pending and waits on a synchronize task behind it; or
    - our task has already been dequeued, which can only happen after
      every task ahead of it -- the write we care about -- has run to
      completion, and each task commits before the next is picked up.

    Clearing an empty id list is the cheapest task to submit: it goes
    through the queue like any other but deletes nothing, because
    `statistic_id IN ()` matches no rows.
    """
    recorder = get_instance(hass)
    recorder.async_clear_statistics([])
    await recorder.async_block_till_done()


async def _async_last_stored(
    hass: HomeAssistant, statistic_id: str
) -> tuple[float, float] | None:
    """Return (start_ts, sum) of the newest stored point, or None.

    Recorder DB reads must go through the recorder's own executor, not
    `hass.async_add_executor_job` -- the recorder owns the session and a
    read from a foreign thread races its writes.
    """
    last_stat = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum"}
    )
    if not (rows := last_stat.get(statistic_id)):
        return None
    return rows[0]["start"], float(rows[0].get("sum") or 0.0)


async def _async_clear_owned_statistics(
    hass: HomeAssistant, statistic_ids: list[str]
) -> list[str]:
    """Wipe the given statistics; return the ids that actually held data.

    Two properties this deliberately has:

    - **It only ever touches ids built by `build_statistic_id`.** The
      caller passes the ids for one service and meter, which are the only
      ones this integration owns. Nothing else in the recorder is
      reachable from here.
    - **It clears every id it was handed, and probes only to report.**
      Clearing an id that holds nothing is a no-op (the recorder deletes
      the metadata rows matching the ids, and matches none). A *missed*
      probe, by contrast, is corruption: the wipe would be skipped while
      `_async_import_series(rebuild=True)` still restarts the running
      total at zero on top of the surviving rows, leaving a permanent
      discontinuity that can only be repaired by wiping the whole series.
      So the probe result decides what is *reported* as rebuilt -- which
      is what keeps a fresh install from being told its statistics were
      rebuilt -- and never what is deleted.

    The probe is only meaningful behind `async_recorder_barrier()`, which
    the caller takes once for the whole import.
    """
    existing = [
        statistic_id
        for statistic_id in statistic_ids
        if await _async_last_stored(hass, statistic_id) is not None
    ]
    if existing:
        _LOGGER.info(
            "Clearing external statistics %s ahead of a full re-import",
            ", ".join(existing),
        )
    # Every id about to be rewritten, not just the ones the probe saw.
    get_instance(hass).async_clear_statistics(list(statistic_ids))
    return existing


async def _async_import_series(
    hass: HomeAssistant,
    statistic_id: str,
    metadata: StatisticMetaData,
    points: list[tuple[datetime, float]],
    *,
    rebuild: bool = False,
) -> SeriesImport:
    """Import one series, resuming the running sum from what is stored.

    With `rebuild` the series has just been cleared, so there is nothing
    to resume from and nothing to skip: the sum restarts at zero and
    every point is written. Reading the last stored point here instead
    would race the queued wipe.
    """
    result = SeriesImport(statistic_id=statistic_id)
    if not points:
        return result
    result.latest = points[-1][0]

    total = 0.0
    last_start_ts: float | None = None
    if not rebuild and (stored := await _async_last_stored(hass, statistic_id)):
        last_start_ts, total = stored

    statistics: list[StatisticData] = []
    for start, value in points:
        if last_start_ts is not None and start.timestamp() <= last_start_ts:
            result.skipped += 1
            continue
        total += value
        statistics.append(StatisticData(start=start, state=value, sum=total))

    if not statistics:
        _LOGGER.debug(
            "%s: all %s returned point(s) are already imported", statistic_id, result.skipped
        )
        return result

    async_add_external_statistics(hass, metadata, statistics)
    result.imported = len(statistics)
    _LOGGER.debug(
        "%s: imported %s point(s) (%s already present), newest %s",
        statistic_id,
        result.imported,
        result.skipped,
        result.latest,
    )
    return result


async def async_import_service(
    hass: HomeAssistant,
    *,
    service: str,
    meter: str | None,
    usage_reads: list[Any],
    cost_reads: list[Any] | None,
    rebuild: bool = False,
) -> ImportOutcome:
    """Import one service's usage (and optionally cost) statistics.

    Every refusal path is soft: it returns `ok=False` with a
    human-readable reason for the diagnostic sensor instead of raising,
    because none of them are failures of the integration -- they are
    states the portal is legitimately in (no data yet in the lag window,
    monthly-only gas, a service the account does not have).

    `rebuild` requests a resolution change: wipe this service's
    statistics and rewrite them from the reads supplied. It is scoped to
    exactly the ids about to be rewritten -- a cost series that is
    disabled or that failed the spacing guard is left alone rather than
    deleted with nothing to replace it -- and it is idempotent, because
    the portal can always be re-asked for the same window.
    """
    if not usage_reads:
        return ImportOutcome(ok=False, reason="the portal returned no reads")

    if not meter:
        return ImportOutcome(
            ok=False,
            reason=(
                "the portal series carries no meter number, so a stable "
                "statistic id cannot be built"
            ),
        )

    spacing = check_import_spacing(usage_reads, MAX_STATISTICS_SPACING)
    if not spacing.ok:
        # Requesting hourly does NOT guarantee hourly: PSE&G gas answers
        # with monthly billing reads whatever was asked for. Nothing is
        # cleared on this path -- refusing to import is not a reason to
        # destroy what is already stored.
        _LOGGER.info("Skipping %s statistics import: %s", service, spacing.reason)
        return ImportOutcome(ok=False, reason=spacing.reason)

    consumption_id = build_statistic_id(service, meter, STAT_KIND_CONSUMPTION)
    cost_id: str | None = None
    if cost_reads:
        cost_spacing = check_import_spacing(cost_reads, MAX_STATISTICS_SPACING)
        if cost_spacing.ok:
            cost_id = build_statistic_id(service, meter, STAT_KIND_COST)
        else:
            _LOGGER.info(
                "Skipping %s cost statistics import: %s", service, cost_spacing.reason
            )

    # Every database read below -- the rebuild probe and, more
    # importantly, the running-sum resume in `_async_import_series` --
    # must see what a previous import already submitted. A missed sum
    # read restarts the total at zero on top of surviving rows, which is
    # a permanent discontinuity in the Energy dashboard.
    await async_recorder_barrier(hass)

    rebuilt: list[str] = []
    if rebuild:
        writing = [consumption_id] + ([cost_id] if cost_id else [])
        rebuilt = await _async_clear_owned_statistics(hass, writing)

    series: list[SeriesImport] = [
        await _async_import_series(
            hass,
            consumption_id,
            _metadata(
                consumption_id,
                f"PSE&G {service} {meter} consumption",
                service,
                STAT_KIND_CONSUMPTION,
            ),
            to_hourly_points(usage_reads, "consumption"),
            rebuild=rebuild,
        )
    ]

    if cost_id:
        series.append(
            await _async_import_series(
                hass,
                cost_id,
                _metadata(
                    cost_id,
                    f"PSE&G {service} {meter} cost",
                    service,
                    STAT_KIND_COST,
                ),
                to_hourly_points(cost_reads or [], "provided_cost"),
                rebuild=rebuild,
            )
        )

    if rebuilt:
        _LOGGER.info(
            "Re-imported %s point(s) into %s at the new resolution",
            sum(entry.imported for entry in series),
            ", ".join(rebuilt),
        )

    return ImportOutcome(ok=True, series=series, rebuilt=rebuilt)
