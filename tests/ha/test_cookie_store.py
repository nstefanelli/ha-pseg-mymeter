"""Cookie serialization and per-account storage.

The round trip has to be exact enough that a restored jar is accepted by
the portal, and independent of aiohttp's own on-disk jar format -- the
whole reason this code exists is that `CookieJar.save()/load()` changed
representation between aiohttp 3.13 and 3.14, which would have turned a
Home Assistant upgrade into "MFA prompt on every restart".
"""

from __future__ import annotations

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from yarl import URL

from custom_components.pseg_mymeter.cookies import (
    CookieStore,
    deserialize_into_jar,
    serialize_jar,
)

PORTAL = URL("https://mysmartenergy.nj.pseg.com")
OKTA = URL("https://id.myaccount.pseg.com")


def make_jar() -> aiohttp.CookieJar:
    """A jar configured the way the integration configures it."""
    return aiohttp.CookieJar(quote_cookie=False)


class TestSerialization:
    async def test_round_trip_preserves_name_value_and_scope(self) -> None:
        source = make_jar()
        source.update_cookies({"MyMeterSession": "abc123"}, response_url=PORTAL)
        source.update_cookies({"sid": "okta-session"}, response_url=OKTA)

        records = serialize_jar(source)
        assert {record["name"] for record in records} == {"MyMeterSession", "sid"}

        target = make_jar()
        assert deserialize_into_jar(target, records) == 2

        # Scope survived: each cookie is offered back to its own host and
        # to nobody else. A session spanning two hosts would otherwise
        # lose half of itself on every restart.
        portal_names = {morsel.key for morsel in target.filter_cookies(PORTAL).values()}
        okta_names = {morsel.key for morsel in target.filter_cookies(OKTA).values()}
        assert portal_names == {"MyMeterSession"}
        assert okta_names == {"sid"}

    async def test_session_cookies_are_kept(self) -> None:
        """The ASP.NET session cookies have no expiry; they are the point."""
        source = make_jar()
        source.update_cookies({"MyMeterSession": "abc123"}, response_url=PORTAL)
        records = serialize_jar(source)
        assert "expires" not in records[0]
        assert records[0]["value"] == "abc123"

    async def test_records_are_json_safe(self) -> None:
        import json

        source = make_jar()
        source.update_cookies({"MyMeterSession": "abc123"}, response_url=PORTAL)
        # Store writes JSON; anything non-serializable would only fail at
        # save time, i.e. after a successful poll, i.e. silently.
        json.loads(json.dumps(serialize_jar(source)))

    async def test_empty_and_malformed_input_is_tolerated(self) -> None:
        target = make_jar()
        assert deserialize_into_jar(target, []) == 0
        assert deserialize_into_jar(target, [{"value": "no name"}]) == 0

    async def test_missing_domain_falls_back_to_the_portal(self) -> None:
        target = make_jar()
        assert deserialize_into_jar(target, [{"name": "s", "value": "v"}]) == 1
        assert "s" in target.filter_cookies(PORTAL)


class TestCookieStore:
    async def test_save_load_remove(self, hass: HomeAssistant) -> None:
        store = CookieStore(hass, "account-a")
        assert await store.async_load() == []

        await store.async_save([{"name": "a", "value": "1"}])
        assert await store.async_load() == [{"name": "a", "value": "1"}]

        await store.async_remove()
        assert await store.async_load() == []

    async def test_accounts_do_not_clobber_each_other(
        self, hass: HomeAssistant
    ) -> None:
        """Two PSE&G accounts share one store file but not one session."""
        a = CookieStore(hass, "account-a")
        b = CookieStore(hass, "account-b")
        await a.async_save([{"name": "a", "value": "1"}])
        await b.async_save([{"name": "b", "value": "2"}])

        assert await a.async_load() == [{"name": "a", "value": "1"}]
        assert await b.async_load() == [{"name": "b", "value": "2"}]

        await a.async_remove()
        assert await b.async_load() == [{"name": "b", "value": "2"}]

    @pytest.mark.parametrize("garbage", [None, "nonsense", 42, {}])
    async def test_corrupt_storage_degrades_to_empty(
        self, hass: HomeAssistant, garbage
    ) -> None:
        store = CookieStore(hass, "account-a")
        await store._store.async_save({"accounts": {"account-a": garbage}})
        assert await store.async_load() == []
