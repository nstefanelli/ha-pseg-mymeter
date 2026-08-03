"""Fixtures for the Home Assistant runtime tests.

Every test in this package is offline. There is no valid SMS code to be
had, so the entire Okta/MyMeter conversation is replayed from the same
trimmed live captures the library suite uses, via `FakePortal`.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

pytest.importorskip(
    "pytest_homeassistant_custom_component",
    reason="Home Assistant runtime tests need pytest-homeassistant-custom-component",
)

from homeassistant.core import HomeAssistant  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.pseg_mymeter.const import (  # noqa: E402
    CONF_COOKIES,
    CONF_IMPORT_COST,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SERVICES,
    CONF_USERNAME,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DOMAIN,
    SERVICE_ELECTRIC,
)

from .portal import FakePortal  # noqa: E402

USERNAME = "User@Example.com"
PASSWORD = "hunter2"
UNIQUE_ID = "mysmartenergy.nj.pseg.com:user@example.com"

# The portal's timestamps are local wall time, so the tests need a zone
# with DST to be meaningful at all -- and PSE&G is a New Jersey utility.
TEST_TIME_ZONE = "America/New_York"


@pytest.fixture(autouse=True)
async def ha_environment(
    recorder_mock: None, enable_custom_integrations: None, hass: HomeAssistant
) -> None:
    """Prepare the instance every test in this package needs.

    The fixture order is load-bearing: `recorder_mock` refuses to run
    once `hass` has been created, and the integration declares `recorder`
    as a dependency, so it has to come first. Merging all three into one
    autouse fixture is the only way to guarantee that ordering.
    """
    await hass.config.async_set_time_zone(TEST_TIME_ZONE)


@pytest.fixture
def portal() -> FakePortal:
    """A fake PSE&G portal, logged out, serving daily electric data."""
    return FakePortal()


@pytest.fixture(autouse=True)
async def offline(portal: FakePortal):
    """Guarantee the suite never opens a socket.

    `async_create_clientsession` is the only door out of this
    integration, so replacing it in both call sites is enough. The
    coordinator and the config flow get *separate* fake sessions, and
    therefore separate cookie jars, matching production.
    """
    coordinator_session = portal.make_session()
    flow_session = portal.make_session()
    with (
        patch(
            "custom_components.pseg_mymeter.coordinator.async_create_clientsession",
            return_value=coordinator_session,
        ),
        patch(
            "custom_components.pseg_mymeter.config_flow.async_create_clientsession",
            return_value=flow_session,
        ),
    ):
        yield coordinator_session, flow_session


def make_entry(
    *,
    options: dict[str, Any] | None = None,
    cookies: list[dict[str, Any]] | None = None,
    unique_id: str = UNIQUE_ID,
) -> MockConfigEntry:
    """Build a config entry for the integration."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=USERNAME,
        unique_id=unique_id,
        data={
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD,
            CONF_COOKIES: cookies if cookies is not None else [],
        },
        options=options
        if options is not None
        else {
            CONF_SCAN_INTERVAL_HOURS: DEFAULT_SCAN_INTERVAL_HOURS,
            CONF_SERVICES: [SERVICE_ELECTRIC],
            CONF_IMPORT_COST: False,
        },
    )


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> MockConfigEntry:
    """Add and set up a config entry."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry
