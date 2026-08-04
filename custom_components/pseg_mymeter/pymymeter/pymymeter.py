"""Retreive data from mymeter.

.. important:: **Timestamp semantics -- read before consuming reads.**

   Every ``start_time``/``end_time`` on a :class:`~.const.UsageRead` or
   :class:`~.const.CostRead` is a **timezone-aware UTC datetime that
   carries local wall time**, because that is what the portal sends.

   Proven by a DST cross-check against the live PSE&G portal
   (2026-08-03): a June point and a December point both land on exactly
   00:00 UTC. If those epochs were true instants at local midnight they
   would differ by an hour across the DST boundary (04:00 UTC in EDT vs
   05:00 UTC in EST). They do not, so the portal is stamping local
   midnight as if it were UTC midnight.

   This library deliberately does **not** "fix" that -- it returns what
   the portal sent, made tz-aware so Home Assistant's recorder accepts
   it (the recorder rejects naive timestamps outright). Consumers must
   reinterpret the wall-clock fields as local time, e.g. in HA::

       wall = read.start_time.replace(
           tzinfo=None, minute=0, second=0, microsecond=0
       )
       utc = dt_util.as_utc(wall.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE))

   Treating them as true instants misfiles every reading by a day.
   ``dt_util.start_of_local_day()`` is **not** the conversion either: it
   was, back when only daily reads were consumed, but it floors to local
   midnight and would collapse a day of hourly reads into one bucket.

.. note:: ``cookie_file`` / :meth:`MyMeter.save_cookies` and
   :meth:`MyMeter.print_data` do blocking file I/O. Do not use them from
   an asyncio event loop (inside Home Assistant, persist cookies with
   ``helpers.storage.Store`` instead).
"""

import contextlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import aiohttp

from .auth import NativeFormAuth, OktaSamlAuth
from .const import (
    SERVICE_UNITS,
    CostRead,
    PortalVariant,
    Service,
    ServiceType,
    UsageInterval,
    UsageRead,
    UsageType,
)
from .exceptions import (
    DataException,
    InvalidAuth,
    SessionExpired,
    TokenErrorException,
)
from .parsers import (
    detect_auth_bounce,
    extract_ajax_html,
    parse_consumption_unit,
    parse_series_points,
    parse_service_options,
    parse_verification_token,
    select_meter_series,
)

DEFAULT_HOST = "https://mymeter.lge-ku.com"


class MyMeter:
    """Class that can get historical data from utility."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        usage_interval: UsageInterval = UsageInterval.HOUR,
        host: str = DEFAULT_HOST,
        auth: NativeFormAuth | OktaSamlAuth | None = None,
        cookie_file: str | Path | None = None,
        variant: PortalVariant = PortalVariant.MYMETER,
    ) -> None:
        self.session: aiohttp.ClientSession = session
        self.username: str = username
        self.password: str = password
        self.usage_interval: UsageInterval = usage_interval
        self.host: str = host.rstrip("/")
        self.auth: NativeFormAuth | OktaSamlAuth = (
            auth if auth is not None else NativeFormAuth()
        )
        self.cookie_file: Path | None = (
            Path(cookie_file).expanduser() if cookie_file else None
        )
        self.variant: PortalVariant = PortalVariant(variant)
        self._service_type: str | None = None
        # Observability for the last ChartData pull. A net-metered solar
        # account can expose delivered/received/netted series, and the
        # selection rule picks exactly one -- consumers need to be able
        # to see what was on offer and what was taken, or a silently
        # wrong pick is undetectable.
        self.last_series_names: list[str] = []
        self.last_selected_series: str | None = None

    async def _async_get_verification_token(self) -> str | None:
        url = f"{self.host}/"
        async with self.session.get(url) as response:
            text = await response.text()
        # The landing page has a hidden input field with the name
        # `__RequestVerificationToken`; extract its `value`.
        return parse_verification_token(text)

    async def _async_set_chart_data(
        self,
        usage_type: UsageType = UsageType.CONSUMPTION,
        chart_overrides: Optional[dict[str, str]] = None,
    ) -> str:
        token = await self._async_get_verification_token()
        if not token:
            raise TokenErrorException

        url = f"{self.host}/Dashboard/Chart/"
        data = {}
        data["__RequestVerificationToken"] = token

        data["UsageInterval"] = self.usage_interval
        data["UsageType"] = usage_type
        data["jsTargetName"] = "StorageType"
        data["EnableHoverChart"] = "true"
        data["Start"] = "2023-11-01"
        data["End"] = "2023-11-15"
        data["IsRangeOpen"] = "False"
        data["MaintainMaxDate"] = "true"
        data["SelectedViaDateRange"] = "False"

        data["ChartComparison"] = "1"
        data["ChartComparison2"] = "0"
        data["ChartComparison3"] = "0"
        data["ChartComparison4"] = "0"

        if chart_overrides:
            data.update(chart_overrides)

        async with self.session.post(url, data=data) as response:
            return await response.text()

    def _load_cookies(self) -> bool:
        """Load a previously saved cookie jar; True when cookies loaded."""
        if self.cookie_file is None or not os.path.exists(self.cookie_file):
            return False
        jar = self.session.cookie_jar
        if not hasattr(jar, "load"):
            return False
        try:
            jar.load(self.cookie_file)
        except Exception:  # corrupt/incompatible jar file — start fresh
            return False
        return True

    def save_cookies(self) -> None:
        """Persist the session cookie jar to cookie_file (if configured).

        Called automatically after successful logins and data pulls;
        harmless no-op when cookie_file is unset or the jar does not
        support save() (aiohttp.CookieJar does).

        **Blocking file I/O.** Do not configure `cookie_file` inside
        Home Assistant; persist the jar with `helpers.storage.Store`
        instead.
        """
        if self.cookie_file is None:
            return
        jar = self.session.cookie_jar
        if not hasattr(jar, "save"):
            return
        with contextlib.suppress(OSError):
            jar.save(self.cookie_file)

    async def _async_session_valid(self) -> bool:
        """Probe the dashboard to see if the loaded cookies still work."""
        okta_host = getattr(self.auth, "okta_host", None)
        async with self.session.get(f"{self.host}/Dashboard") as response:
            html = await response.text()
            url = str(response.url)
        return not detect_auth_bounce(html, url, okta_host=okta_host)

    async def _async_login(self) -> None:
        """Login and set session for data extraction."""
        await self.auth.async_login(
            self.session, self.host, self.username, self.password
        )

    async def async_login(self) -> None:
        """Login to site, reusing saved cookies when possible.

        When cookie_file is set and holds a still-valid MyMeter session
        (verified live 2026-08-03: MyMeter cookies survive across fresh
        processes), no credentials or MFA round-trip is needed at all.
        Otherwise a full login runs and the fresh cookies are saved.

        With an OktaSamlAuth against an MFA-enforcing org (e.g. PSEG NJ)
        this raises MfaRequired after triggering the factor challenge;
        collect the passcode from the user and call async_complete_mfa().
        """
        if self._load_cookies() and await self._async_session_valid():
            return
        await self._async_login()
        self.save_cookies()

    async def async_complete_mfa(self, pass_code: str) -> None:
        """Finish an MFA login started by async_login().

        Only meaningful for OktaSamlAuth; verifies the passcode against
        the in-flight challenge and completes the SAML flow.

        On `MfaInvalidPasscode` the challenge is still live: call this
        again with a corrected code rather than restarting async_login(),
        which would send a new SMS. `MfaChallengeExpired` means the
        challenge is dead and the login must be restarted;
        `AccountLockedOut` means stop retrying.
        """
        if not isinstance(self.auth, OktaSamlAuth):
            raise InvalidAuth("MFA completion requires OktaSamlAuth")
        await self.auth.async_complete_mfa(self.session, self.host, pass_code)
        self.save_cookies()

    def select_service(self, service: ServiceType | Service | str | None) -> None:
        """Scope subsequent data pulls to a service (dual-fuel accounts).

        Pass a ServiceType, a Service from async_get_services(), a raw
        SetServiceType value, or None to clear the selection and use the
        dashboard's current service. Applied via
        /Dashboard/SetServiceType on the next data pull (PSEG variant).
        """
        if isinstance(service, Service):
            service = service.service_type
        self._service_type = str(service) if service is not None else None

    async def async_get_services(self) -> list[Service]:
        """Enumerate services (fuels) on the account (PSEG variant).

        Requires a prior async_login(). Runs a minimal chart configure
        POST and parses the `setServiceTypeChartButton` entries out of
        the AjaxResults widget HTML (live-verified 2026-08-03). Returns
        an empty list when the portal exposes no service switcher.
        """
        end = datetime.now()
        start = end - timedelta(days=7)
        envelope = await self._async_pseg_chart(
            start, end, UsageType.CONSUMPTION
        )
        return parse_service_options(extract_ajax_html(envelope))

    async def _async_pseg_dashboard_html(self) -> tuple[str, str]:
        """GET the dashboard, switching service first when one is selected.

        /Dashboard/SetServiceType?ServiceType=N responds with the
        dashboard HTML for that service, carrying the fresh
        __RequestVerificationToken needed for the chart POST.

        Returns (html, final_url) and raises `SessionExpired` when the
        request bounced to the login wall. This is the *data* path, so
        the check has to live here rather than only in a separate
        liveness probe: a session that dies between a probe and the pull
        behind it would otherwise surface as a missing verification
        token, which reads as a portal bug rather than as "log in again".
        """
        if self._service_type is not None:
            url = (
                f"{self.host}/Dashboard/SetServiceType"
                f"?ServiceType={self._service_type}"
            )
        else:
            url = f"{self.host}/Dashboard"
        async with self.session.get(url) as response:
            html = await response.text()
            final_url = str(response.url)
        if detect_auth_bounce(
            html, final_url, okta_host=getattr(self.auth, "okta_host", None)
        ):
            raise SessionExpired(
                "The portal session is no longer valid (request for "
                f"{url} landed on the login page)"
            )
        return html, final_url

    async def _async_pseg_chart(
        self,
        start: datetime,
        end: datetime,
        usage_type: UsageType,
    ) -> dict[str, Any]:
        """Configure the chart state (PSEG contract) and return the envelope.

        Form contract verified live against PSEG NJ MySmartEnergy
        (2026-08-03). Notably `jsTargetName` must name the control being
        changed ("UsageInterval"); the upstream "StorageType" value does
        not apply here.
        """
        html, _ = await self._async_pseg_dashboard_html()
        token = parse_verification_token(html)
        if not token:
            raise TokenErrorException
        form = {
            "__RequestVerificationToken": token,
            "UsageInterval": str(self.usage_interval),
            "UsageType": str(usage_type),
            "Start": start.strftime("%Y-%m-%d"),
            "End": end.strftime("%Y-%m-%d"),
            "jsTargetName": "UsageInterval",
            "EnableHoverChart": "true",
            "IsRangeOpen": "False",
            "MaintainMaxDate": "false",
            "SelectedViaDateRange": "True",
            "ChartComparison": "1",
            "ChartComparison2": "0",
            "ChartComparison3": "0",
            "ChartComparison4": "0",
        }
        async with self.session.post(
            f"{self.host}/Dashboard/Chart/", data=form
        ) as response:
            text = await response.text()
        try:
            return json.loads(text)
        except json.JSONDecodeError as err:
            raise DataException(
                "Chart configure did not return an AjaxResults envelope"
            ) from err

    async def _async_get_pseg_points(
        self,
        start_date: datetime,
        end_date: Optional[datetime],
        usage_type: UsageType,
    ) -> tuple[list[tuple[int, float]], str | None]:
        """Fetch and select the meter series (PSEG contract).

        Returns ((epoch_ms, value) points, consumption unit). The unit is
        read from the chart widget's "Consumption (kWh|CCF)" option, with
        the service-type mapping as fallback — the series itself carries
        no unit. The portal caps granularity at what the meter records
        (PSEG gas returns monthly billing reads regardless of the
        requested interval), so callers must not assume the requested
        spacing.
        """
        end = end_date or datetime.now()
        envelope = await self._async_pseg_chart(start_date, end, usage_type)
        widget_html = extract_ajax_html(envelope)
        unit = parse_consumption_unit(widget_html) or SERVICE_UNITS.get(
            self._service_type
        )

        start_ms = int(start_date.timestamp() * 1000)
        end_ms = int(end.timestamp() * 1000)
        data_url = (
            f"{self.host}/Dashboard/ChartData?"
            f"unixTimeStart={start_ms}&unixTimeEnd={end_ms}"
        )
        payload = json.loads(await self._fetch_page(data_url))
        if not isinstance(payload, dict):
            # A JSON body that is not an object -- `null`, or a bare list
            # -- is a legal parse and an illegal envelope. Reaching
            # `.get()` on it raises AttributeError, which escapes every
            # handler the caller has and takes the entities unavailable
            # with a traceback instead of a stated reason.
            raise DataException(
                f"ChartData returned a {type(payload).__name__}, not an object"
            )
        self.save_cookies()

        self.last_series_names = [
            str(entry.get("name"))
            for entry in (payload.get("Data") or {}).get("series") or []
            if entry.get("name")
        ]
        series = select_meter_series(payload)
        self.last_selected_series = series.get("name") if series else None
        if series is None:
            raise DataException("No meter series in ChartData response.")
        return parse_series_points(series), unit

    def _points_to_intervals(
        self, points: list[tuple[int, float]]
    ) -> list[tuple[datetime, datetime, float]]:
        """Turn (epoch_ms, value) points into (start, end, value) intervals.

        Point spacing is inferred from consecutive timestamps rather than
        the requested interval, because the portal may return coarser
        data than requested (e.g. monthly gas billing reads).

        Datetimes are tz-aware UTC carrying local wall time -- see the
        module docstring. Never strip the tzinfo: HA's recorder rejects
        naive timestamps outright.
        """
        if not points:
            return []
        if len(points) >= 2:
            trailing_diff = timedelta(
                milliseconds=points[-1][0] - points[-2][0]
            )
        else:
            trailing_diff = self.usage_interval.to_timedelta()

        starts = [
            datetime.fromtimestamp(ts / 1000, tz=timezone.utc) for ts, _ in points
        ]
        intervals: list[tuple[datetime, datetime, float]] = []
        for index, ((_, value), start_time) in enumerate(zip(points, starts)):
            if index + 1 < len(starts):
                end_time = starts[index + 1]
            else:
                end_time = start_time + trailing_diff
            intervals.append((start_time, end_time, value))
        return intervals

    async def _fetch_page(self, url) -> Any:
        async with self.session.get(url) as response:
            return await response.text()

    async def async_get_usage_reads(
        self,
        start_date: datetime,
        end_date: Optional[datetime] = None,
        chart_overrides: Optional[dict[str, str]] = None,
    ) -> list[UsageRead] | None:
        """Return Usage Reads."""
        if self.variant is PortalVariant.PSEG:
            points, unit = await self._async_get_pseg_points(
                start_date, end_date, UsageType.CONSUMPTION
            )
            if not points:
                raise DataException("No usage data returned.")
            return [
                UsageRead(
                    start_time=start_time,
                    end_time=end_time,
                    consumption=value,
                    unit_of_measurement=unit or "",
                )
                for start_time, end_time, value in self._points_to_intervals(points)
            ]
        reads = await self._async_get_dated_data(
            start_date=start_date,
            end_date=end_date,
            cost_or_consumption=UsageType.CONSUMPTION,
            chart_overrides=chart_overrides,
        )
        if not reads:
            raise DataException("No usage data returned.")
        data_series = reads.get("data", [])
        # Calculate the time diff
        if len(data_series) > 2:
            t1 = datetime.fromtimestamp(data_series[0].get("x") / 1000, tz=timezone.utc)
            t2 = datetime.fromtimestamp(data_series[1].get("x") / 1000, tz=timezone.utc)
            time_diff = t2 - t1
        else:
            time_diff = self.usage_interval.to_timedelta()

        # Unit of measure
        unit_of_measurement = reads.get("tooltip").get("valueSuffix").strip()

        # Loop over data
        result: list[UsageRead] = []
        for data in data_series:
            s = data.get("x")
            # tz-aware UTC carrying local wall time; see module docstring.
            start_time = datetime.fromtimestamp(s / 1000, tz=timezone.utc)
            end_time = start_time + time_diff
            consumption = data.get("y")
            result.append(
                UsageRead(
                    start_time=start_time,
                    end_time=end_time,
                    consumption=consumption,
                    unit_of_measurement=unit_of_measurement,
                )
            )
        return result

    async def async_get_cost_reads(
        self,
        start_date: datetime,
        end_date: Optional[datetime] = None,
        chart_overrides: Optional[dict[str, str]] = None,
    ) -> list[CostRead] | None:
        """Return Cost Reads."""
        if self.variant is PortalVariant.PSEG:
            points, _ = await self._async_get_pseg_points(
                start_date, end_date, UsageType.COST
            )
            if not points:
                raise DataException("No cost data returned.")
            return [
                CostRead(
                    start_time=start_time,
                    end_time=end_time,
                    provided_cost=value,
                )
                for start_time, end_time, value in self._points_to_intervals(points)
            ]
        reads = await self._async_get_dated_data(
            start_date=start_date,
            end_date=end_date,
            cost_or_consumption=UsageType.COST,
            chart_overrides=chart_overrides,
        )
        if not reads:
            raise DataException("No cost data returned.")
        data_series = reads.get("data", [])
        if len(data_series) > 2:
            t1 = datetime.fromtimestamp(data_series[0].get("x") / 1000, tz=timezone.utc)
            t2 = datetime.fromtimestamp(data_series[1].get("x") / 1000, tz=timezone.utc)
            time_diff = t2 - t1
        else:
            time_diff = self.usage_interval.to_timedelta()

        # Loop over data
        result: list[CostRead] = []
        for data in data_series:
            s = data.get("x")
            # tz-aware UTC carrying local wall time; see module docstring.
            start_time = datetime.fromtimestamp(s / 1000, tz=timezone.utc)
            end_time = start_time + time_diff
            cost = data.get("y")
            result.append(
                CostRead(
                    start_time=start_time,
                    end_time=end_time,
                    provided_cost=cost,
                )
            )
        return result

    async def _async_get_dated_data(
        self,
        start_date: datetime,
        end_date: Optional[datetime] = None,
        cost_or_consumption: UsageType = UsageType.CONSUMPTION,
        print_data: bool = False,
        chart_overrides: Optional[dict[str, str]] = None,
    ) -> Any | None:
        """Gets data between two dates."""
        # Set start and end times.
        start = int(start_date.timestamp() * 1000)
        end = int((end_date or datetime.now()).timestamp() * 1000)

        # Set chart type (cost or consumption)
        await self._async_set_chart_data(
            usage_type=cost_or_consumption, chart_overrides=chart_overrides
        )

        data_url = (
            f"{self.host}/Dashboard/ChartData?"
            + f"_=1&unixTimeStart={start}&unixTimeEnd={end}"
        )
        data = json.loads(await self._fetch_page(data_url))
        # The pull worked, so the session cookies are known-good; refresh
        # the persisted jar (MyMeter may have rotated cookies).
        self.save_cookies()
        if print_data:
            return data
        series_data_list = data.get("Data").get("series")
        # Return only the desired series_data.
        for series_data in series_data_list:
            if series_data.get("name"):
                data_series = series_data.get("data", [])
                if len(data_series) > 1:
                    y_data = data_series[0].get("y", 0)
                    tr_data = data_series[0].get("tr", None)
                else:
                    y_data = 0
                    tr_data = None
                if len(data_series) > 1 and y_data > 0 and not tr_data:
                    return series_data

        return None

    async def print_data(
        self,
        start_date: datetime,
        filename: str = "meter_data",
        end_date: Optional[datetime] = None,
        cost_or_consumption: UsageType = UsageType.CONSUMPTION,
    ) -> None:
        """Print data to file (debug helper).

        **Blocking file I/O** -- never call this from an event loop. Kept
        for parity with upstream; the HA integration does not use it.
        """
        data = await self._async_get_dated_data(
            start_date=start_date,
            end_date=end_date,
            cost_or_consumption=cost_or_consumption,
            print_data=True,
        )
        if "." in filename:
            filename = filename.split(".")[0]
        full_filename = f"{filename}.json"
        if data:
            with open(full_filename, "w", encoding="utf-8") as f:
                f.write(json.dumps(data))
