# PSE&G MySmartEnergy for Home Assistant

Home Assistant custom integration for **PSE&G New Jersey**'s
[MySmartEnergy](https://mysmartenergy.nj.pseg.com) portal (an Accelerated
Innovations *MyMeter* deployment), fronted by Okta SAML SSO.

It imports your electric and gas usage as **external statistics**, the
same shape the built-in `opower` integration uses — the portal's data is
one to two days delayed, so this is deliberately *not* a live sensor.

> **Status: functional, not yet run against a live account.** The
> config flow, coordinator, statistics import and diagnostic sensors are
> all in place and covered by an offline test suite. Nothing has been
> exercised against the real portal from inside Home Assistant yet, so
> treat the first setup as the smoke test.

## Installation

1. Add this repository to HACS as a custom repository (category
   *Integration*) and install it, or copy
   `custom_components/pseg_mymeter/` into your `config/custom_components/`.
2. Restart Home Assistant — a restart, not a reload: Python caches
   imported modules.
3. **Settings → Devices & Services → Add Integration → PSE&G
   MySmartEnergy.** Enter your PSE&G My Account email and password, then
   the one-time code that gets texted to you.
4. **Settings → Devices & Services → PSE&G MySmartEnergy → Configure**
   for the poll interval, which services to import, and whether to
   import cost.

If you mistype the code, just retype it — no new code is sent and the
one on your phone is still valid.

## What you get

Two diagnostic sensors (*Last successful sync*, *Latest data point*) and
one external statistic per meter per service:

```
pseg_mymeter:<service>_<meter>_consumption
pseg_mymeter:<service>_<meter>_cost          # only with "import cost" on
```

Alarm on the **age** of the two sensors, not on their availability — see
the design note below.

## Why this exists

The Sonix IQ 425 gas meter PSE&G installed is FlexNet-only, so `rtlamr`
cannot read it over RF any more. The usage data *is* published in the
MySmartEnergy portal, so this integration takes the cloud path.

## How it works

```
POST id.myaccount.pseg.com/api/v1/authn      -> MFA_REQUIRED
POST <factor>/verify {stateToken}            -> SMS code sent
POST <factor>/verify {stateToken, passCode}  -> sessionToken
GET  mysmartenergy.nj.pseg.com/Saml/.../SignIn  -> Okta app URL
GET  <app URL>?sessionToken=...              -> auto-submit SAMLResponse form
POST <ACS URL>                               -> MyMeter session cookies
GET  /Dashboard/SetServiceType?ServiceType=N -> pick electric (1) / gas (4)
POST /Dashboard/Chart/                       -> configure interval
GET  /Dashboard/ChartData?unixTimeStart&End  -> Data.series[] of [epoch_ms, value]
```

All of the above was verified against a live session on 2026-08-03.

## Design notes

Things that are easy to get wrong here, and were:

- **The portal's epoch timestamps are local wall time stamped as UTC.**
  A June point and a December point both land on exactly 00:00 UTC —
  true instants at local midnight would differ by an hour across DST.
  Convert with `dt_util.start_of_local_day()`, never
  `dt_util.utc_from_timestamp()`. Getting this wrong misfiles every
  reading by a day and requires wiping the whole statistic to fix.
- **MFA is mandatory.** `rememberDevice=true` plus a persistent
  `context.deviceToken` does not suppress the next challenge; that is
  org policy. Session cookies are persisted (via `helpers.storage.Store`)
  precisely so a restart does not mean another SMS.
- **One process, one cookie jar.** A jar file shared between processes
  killed the portal session in under three minutes; a single process
  holding one in-memory jar survived 94+ minutes. Inside HA this is
  automatic, but it means the standalone probe scripts must be retired
  when this goes live — two independent sessions on one account is the
  configuration that broke.
- **Gas is monthly-only today.** PSE&G returns monthly *billing* reads
  for gas regardless of the interval requested, until the AMI feed
  reaches MyMeter. A month's CCF in a single hourly bucket would corrupt
  the Energy dashboard, so a spacing guard refuses any series coarser
  than 26 h. Selecting gas early is harmless: the import is skipped with
  a stated reason and starts working by itself the day daily reads
  appear.
- **Electric is not a second grid source.** HA *sums* grid consumption
  sources, so adding it to the Energy dashboard would double every kWh,
  dollar and CO₂ figure. Import it as a standalone statistic and chart it
  against your existing grid sensor in a `statistics-graph` card.
- Polling defaults to **12 h** (configurable 1–24 h). The source data
  refreshes about daily; each poll may trigger a fresh login and
  therefore an SMS, and hammering a utility SSO account risks an Okta
  lockout. Changing the interval is applied in place — it never tears
  the session down, so it can never cost you a text message.
- **Availability lies for this data class.** A dead portal session
  leaves every statistic in place and every entity "available" while the
  data quietly stops advancing. The honest health signal is the *age* of
  the two diagnostic sensors, e.g. alarm when *Last successful sync* is
  older than a day or *Latest data point* is older than three.
- **A wrong MFA code must never re-authenticate.** Re-running authn
  sends a second SMS, which invalidates the code already on the user's
  phone — an unwinnable loop that also walks the account towards an Okta
  lockout. The flow reuses the in-flight challenge instead, and the test
  suite asserts the HTTP request count to prove it.

## Layout

```
custom_components/pseg_mymeter/
├── manifest.json
├── __init__.py            # config entry lifecycle, options listener
├── const.py
├── config_flow.py         # user + MFA + reauth + options
├── coordinator.py         # session handling and polling
├── statistics_import.py   # timestamps, statistic ids, sum continuity
├── cookies.py             # Store-backed cookie persistence
├── sensor.py              # the two diagnostic timestamps
├── diagnostics.py
├── strings.json + translations/en.json
└── pymymeter/             # vendored portal client — see VENDORED.md
tests/                     # library suite: offline, no HA required
tests/ha/                  # runtime suite: offline, needs HA test deps
```

The portal client is **vendored**, not a dependency, so there is exactly
one place to fix a bug. See
[`custom_components/pseg_mymeter/pymymeter/VENDORED.md`](custom_components/pseg_mymeter/pymymeter/VENDORED.md)
for the upstream commit and the full list of local modifications
(BeautifulSoup removed, tz-aware timestamps, MFA retry semantics, the
spacing guard).

## Development

Everything, including the Home Assistant runtime tests:

```bash
uv run --no-project --python 3.13 \
  --with pytest-homeassistant-custom-component pytest -q
```

The library suite alone, with no Home Assistant install at all (the
`tests/ha/` package skips itself):

```bash
uv run --no-project --python 3.13 --with pytest,aiohttp,pytest-asyncio pytest -q
```

Both suites are fully offline — every HTTP interaction is a fake session
replaying trimmed, anonymized captures from the live portal, and the
runtime suite additionally patches `async_create_clientsession` in both
call sites so a socket cannot be opened by accident.

## Security and privacy

**Your PSE&G password is stored in plain text** in Home Assistant's
`config/.storage/core.config_entries`, like every other HA integration
that authenticates with a password. Two things follow from that, and
they matter more here than usual because this is a **PSE&G My Account**
credential — the same login as your billing and payment details:

- Anything that can read your `config` directory can read it. If you
  expose `/config` over Samba/CIFS, or back it up to a NAS or an
  off-site target, that credential travels with it.
- It is captured in Home Assistant snapshots and any backup of them.

The integration does what it can on its side: session cookies are kept
in a private cookie jar (not HA's shared client session, so no other
integration sees them), diagnostics downloads redact the password,
cookies, `sessionToken` and `stateToken`, and no SAML response or
`Set-Cookie` header is ever logged.

If your account offers a lower-privilege portal-only login, prefer it.

### For contributors

This repository contains **no credentials, tokens, cookies or real
account identifiers**, in the working tree or in git history. Test
fixtures are anonymized captures: meter numbers are placeholders, the
SAML blob decodes to `<samlp:Response>fake</samlp:Response>`, tokens are
literal strings like `FakeSessionToken`, phone numbers are `XXX`-masked
and e-mail addresses use `example.com`.

Please keep it that way — when adding a fixture from a live session,
scrub the meter/account number, any `SAMLResponse`, every `Set-Cookie`
value, and both Okta token fields before committing.

## Credits

The portal client is derived from
[`myztillx/mymeter`](https://github.com/myztillx/mymeter) by Samuel
Geist (MIT), via the [`nstefanelli/mymeter`](https://github.com/nstefanelli/mymeter)
`pseg-nj` fork which adds host parameterization, the Okta SAML auth
strategy and the PSE&G data contract. Generally-useful changes are
offered back upstream.

## License

MIT — see [LICENSE](LICENSE).
