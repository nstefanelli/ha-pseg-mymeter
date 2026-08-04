"""Offline tests for the PSEG MySmartEnergy data-fetch contract.

All fixtures are trimmed/anonymized captures from a live
mysmartenergy.nj.pseg.com session (2026-08-03).
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from pymymeter import (
    MyMeter,
    PortalVariant,
    Service,
    ServiceType,
    UsageInterval,
)
from pymymeter.exceptions import DataException
from pymymeter.parsers import (
    extract_ajax_html,
    parse_consumption_unit,
    parse_series_points,
    select_meter_series,
)

from .fakes import FakeResponse, FakeSession

FIXTURES = Path(__file__).parent / "fixtures"

HOST = "https://mysmartenergy.nj.pseg.com"


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def load_json(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def make_envelope(widget_html: str) -> dict:
    """Wrap widget HTML in an AjaxResults envelope like /Dashboard/Chart/."""
    return {
        "AjaxResults": [
            {"Identifier": "#ajaxContent", "Action": "Replace", "Value": widget_html},
            {"Identifier": None, "Action": "Append", "Value": "<div>"},
        ],
        "Data": None,
    }


class TestExtractAjaxHtml:
    def test_concatenates_values(self):
        html = extract_ajax_html(make_envelope("<p>widget</p>"))
        assert "<p>widget</p>" in html
        assert "<div>" in html

    def test_handles_missing_results(self):
        assert extract_ajax_html({}) == ""
        assert extract_ajax_html({"AjaxResults": [{"Value": None}]}) == ""


class TestParseConsumptionUnit:
    def test_gas_widget(self):
        assert parse_consumption_unit(load_text("service_buttons.html")) == "CCF"

    def test_electric(self):
        assert parse_consumption_unit("<option>Consumption (kWh)</option>") == "kWh"

    def test_missing(self):
        assert parse_consumption_unit("<option>Dollar ($)</option>") is None


class TestSelectMeterSeries:
    """The named-meter-series selection rule against live series shapes."""

    def test_gas_series_selected(self):
        series = select_meter_series(load_json("chartdata_gas.json"))
        assert series["name"] == "000000012345 (PGBRSGH)"

    def test_electric_series_selected(self):
        series = select_meter_series(load_json("chartdata_electric.json"))
        assert series["name"] == "Meter #000000012345 (Residential Service (RS))"

    def test_skips_unnamed_temperature_and_markers(self):
        payload = load_json("chartdata_gas.json")
        # Drop the meter series; nothing else may be selected.
        payload["Data"]["series"] = [
            s
            for s in payload["Data"]["series"]
            if s.get("name") != "000000012345 (PGBRSGH)"
        ]
        assert select_meter_series(payload) is None

    def test_invisible_meter_series_skipped(self):
        payload = load_json("chartdata_gas.json")
        for series in payload["Data"]["series"]:
            if series.get("name") == "000000012345 (PGBRSGH)":
                series["visible"] = False
        assert select_meter_series(payload) is None

    def test_empty_payload(self):
        assert select_meter_series({}) is None
        assert select_meter_series({"Data": {"series": []}}) is None

    def test_multiple_matches_warn_and_name_the_alternatives(self, caplog):
        """A net-metered account is how this goes silently wrong.

        Delivered / received / netted series all carry the meter number.
        Taking the first is a guess, and a wrong guess welds the wrong
        quantity onto a running total -- unfixable in place. So the ones
        not taken have to be named somewhere.
        """
        payload = load_json("chartdata_electric.json")
        meter_series = next(
            s
            for s in payload["Data"]["series"]
            if str(s.get("name") or "").startswith("Meter")
        )
        received = dict(meter_series)
        received["name"] = "Meter #000000012345 (Received)"
        payload["Data"]["series"].append(received)

        with caplog.at_level(logging.WARNING):
            chosen = select_meter_series(payload)

        assert chosen["name"] == "Meter #000000012345 (Residential Service (RS))"
        assert "2 meter series matched" in caplog.text
        assert "Meter #000000012345 (Received)" in caplog.text

    def test_a_single_match_is_silent(self, caplog):
        with caplog.at_level(logging.WARNING):
            select_meter_series(load_json("chartdata_electric.json"))
        assert "meter series matched" not in caplog.text


class TestParseSeriesPoints:
    def test_dict_points_with_null_skipped(self):
        series = select_meter_series(load_json("chartdata_gas.json"))
        points = parse_series_points(series)
        # 5 monthly reads, one with y=null dropped.
        assert len(points) == 4
        assert points[0] == (1748736000000, 24.044)
        assert all(value is not None for _, value in points)

    def test_list_pair_points_with_null_skipped(self):
        series = select_meter_series(load_json("chartdata_electric.json"))
        points = parse_series_points(series)
        assert points == [
            (1753747200000, 30.1),
            (1753920000000, 28.7),
            (1754006400000, 31.9),
        ]

    def test_empty_series(self):
        assert parse_series_points({"data": []}) == []
        assert parse_series_points({}) == []


class TestPsegMyMeterFlow:
    """End-to-end (offline) PSEG variant data pulls."""

    def _meter(self, chartdata_fixture: str, interval=UsageInterval.DAY):
        session = FakeSession()
        widget = load_text("service_buttons.html")
        session.route(
            "GET",
            "/Dashboard/SetServiceType",
            FakeResponse(url=f"{HOST}/Dashboard", text=widget),
        )
        session.route(
            "GET", "/Dashboard", FakeResponse(url=f"{HOST}/Dashboard", text=widget)
        )
        session.route(
            "POST",
            "/Dashboard/Chart/",
            FakeResponse(text=json.dumps(make_envelope(widget))),
        )
        session.route(
            "GET",
            "/Dashboard/ChartData",
            FakeResponse(text=load_text(chartdata_fixture)),
        )
        meter = MyMeter(
            session,
            "user@example.com",
            "pw",
            usage_interval=interval,
            host=HOST,
            variant=PortalVariant.PSEG,
        )
        return meter, session

    def test_gas_pull_uses_setservicetype_and_correct_form(self):
        meter, session = self._meter("chartdata_gas.json")
        meter.select_service(ServiceType.NATURAL_GAS)
        start = datetime(2025, 5, 1)
        reads = run(
            meter.async_get_usage_reads(start_date=start, end_date=datetime(2025, 11, 1))
        )

        # Service switch used the verified endpoint and value.
        switch_calls = session.requests_to("/Dashboard/SetServiceType")
        assert switch_calls and "ServiceType=4" in switch_calls[0][1]

        # The chart POST used the fresh widget token and the verified
        # field values (jsTargetName names the control being changed).
        chart_form = session.requests_to("/Dashboard/Chart/")[0][2]["data"]
        assert chart_form["__RequestVerificationToken"] == "CfDJ8FakeWidgetToken0000"
        assert chart_form["jsTargetName"] == "UsageInterval"
        assert chart_form["UsageInterval"] == "6"
        assert chart_form["UsageType"] == "1"
        assert chart_form["Start"] == "2025-05-01"
        assert chart_form["End"] == "2025-11-01"
        assert chart_form["MaintainMaxDate"] == "false"
        assert chart_form["SelectedViaDateRange"] == "True"
        assert chart_form["IsRangeOpen"] == "False"

        # ChartData fetched with millisecond bounds.
        data_calls = session.requests_to("/Dashboard/ChartData")
        assert "unixTimeStart=" in data_calls[0][1]
        assert "unixTimeEnd=" in data_calls[0][1]

        # Gas ignores the daily request and returns monthly billing
        # reads; spacing is inferred, never errored on.
        assert len(reads) == 4
        assert reads[0].consumption == 24.044
        assert reads[0].unit_of_measurement == "CCF"
        # End of each read is the next read's start (monthly spacing).
        assert reads[0].end_time == reads[1].start_time
        assert reads[0].end_time - reads[0].start_time == timedelta(days=30)

    def test_electric_daily_pull(self):
        meter, session = self._meter("chartdata_electric.json")
        meter.select_service(ServiceType.ELECTRIC)
        reads = run(
            meter.async_get_usage_reads(
                start_date=datetime(2025, 7, 28), end_date=datetime(2025, 8, 2)
            )
        )
        # The null-value day is skipped; the gap widens that interval.
        assert [r.consumption for r in reads] == [30.1, 28.7, 31.9]
        assert reads[0].end_time - reads[0].start_time == timedelta(days=2)
        assert reads[-1].end_time - reads[-1].start_time == timedelta(days=1)
        # Unit comes from the widget's Consumption option (the fixture
        # widget is the gas one, so CCF here; see TestParseConsumptionUnit
        # for the kWh shape).
        assert reads[0].unit_of_measurement == "CCF"

    def test_no_service_selected_uses_dashboard(self):
        meter, session = self._meter("chartdata_gas.json")
        run(meter.async_get_usage_reads(start_date=datetime(2025, 5, 1)))
        assert not session.requests_to("/Dashboard/SetServiceType")
        assert session.requests_to("/Dashboard")

    def test_cost_reads(self):
        meter, session = self._meter("chartdata_gas.json")
        meter.select_service(ServiceType.NATURAL_GAS)
        reads = run(meter.async_get_cost_reads(start_date=datetime(2025, 5, 1)))
        assert [r.provided_cost for r in reads] == [24.044, 20.867, 18.5, 26.1]
        chart_form = session.requests_to("/Dashboard/Chart/")[0][2]["data"]
        assert chart_form["UsageType"] == "3"

    def test_get_services_enumerates_from_envelope(self):
        meter, session = self._meter("chartdata_gas.json")
        services = run(meter.async_get_services())
        assert services == [
            Service(service_type="1", label="Electric", active=False),
            Service(service_type="4", label="Natural Gas", active=True),
            Service(service_type="23", label="Billing", active=False),
        ]

    def test_missing_meter_series_raises(self):
        meter, session = self._meter("chartdata_gas.json")
        payload = load_json("chartdata_gas.json")
        payload["Data"]["series"] = [
            s for s in payload["Data"]["series"] if not s.get("name")
        ]
        session.routes = [
            r for r in session.routes if r[1] != "/Dashboard/ChartData"
        ]
        session.route(
            "GET", "/Dashboard/ChartData", FakeResponse(text=json.dumps(payload))
        )
        with pytest.raises(DataException):
            run(meter.async_get_usage_reads(start_date=datetime(2025, 5, 1)))
