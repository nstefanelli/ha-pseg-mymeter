"""Diagnostics must never leak a way back into the account.

A MyMeter session cookie is a bearer credential for a logged-in utility
account, so an unredacted diagnostics download pasted into a bug report
would hand over the account without needing the password or an SMS code.
"""

from __future__ import annotations

import json

from homeassistant.core import HomeAssistant

from custom_components.pseg_mymeter.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .conftest import PASSWORD, USERNAME, make_entry, setup_entry
from .portal import FakePortal

STORED_COOKIE = [
    {
        "name": "MyMeterSession",
        "value": "super-secret-session-value",
        "domain": "mysmartenergy.nj.pseg.com",
        "path": "/",
    }
]


async def test_secrets_are_redacted(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    portal.logged_in = True
    entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    blob = json.dumps(diagnostics, default=str)

    assert PASSWORD not in blob
    assert "super-secret-session-value" not in blob
    assert USERNAME not in blob
    assert diagnostics["entry"]["data"]["password"] == "**REDACTED**"
    assert diagnostics["entry"]["data"]["cookies"] == "**REDACTED**"


async def test_useful_context_survives(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Redaction that removes the diagnosis is not a win."""
    portal.logged_in = True
    entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    electric = diagnostics["services"]["electric"]

    assert electric["status"] == "ok"
    assert electric["meter"] == "000000012345"
    assert electric["statistic_ids"] == [
        "pseg_mymeter:electric_000000012345_consumption"
    ]
    assert "Temperature" in electric["series_offered"]
    assert diagnostics["coordinator"]["update_interval"] == "12:00:00"
    # The pipeline's own health, not just the coordinator's, so a
    # download stands on its own.
    assert diagnostics["coordinator"]["status"] == "ok"
    assert diagnostics["coordinator"]["reason"] is None
    assert diagnostics["coordinator"]["data_interval"] == "hourly"
    assert diagnostics["coordinator"]["latest_data_point"] is not None
