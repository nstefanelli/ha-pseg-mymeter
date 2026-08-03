# PSE&G MySmartEnergy for Home Assistant

Home Assistant custom integration for **PSE&G New Jersey**'s
[MySmartEnergy](https://mysmartenergy.nj.pseg.com) portal (an Accelerated
Innovations *MyMeter* deployment), fronted by Okta SAML SSO.

It imports your electric and gas usage as **external statistics**, the
same shape the built-in `opower` integration uses — the portal's data is
one to two days delayed, so this is deliberately *not* a live sensor.

> **Status: phase 1 — not yet functional.** The repository currently
> ships the vendored portal client (fully tested) and the integration
> scaffold. The config flow, coordinator and statistics import land in
> phase 2. Installing it now will do nothing useful.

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
  lockout.

## Layout

```
custom_components/pseg_mymeter/
├── manifest.json
├── __init__.py            # config entry lifecycle
├── const.py
├── strings.json + translations/en.json
└── pymymeter/             # vendored portal client — see VENDORED.md
tests/                     # offline suite, no network, no HA required
```

The portal client is **vendored**, not a dependency, so there is exactly
one place to fix a bug. See
[`custom_components/pseg_mymeter/pymymeter/VENDORED.md`](custom_components/pseg_mymeter/pymymeter/VENDORED.md)
for the upstream commit and the full list of local modifications
(BeautifulSoup removed, tz-aware timestamps, MFA retry semantics, the
spacing guard).

## Development

```bash
uv run --no-project --python 3.13 --with pytest,aiohttp pytest -q
```

The suite is fully offline — every HTTP interaction is a fake session
replaying trimmed, anonymized captures from the live portal. No Home
Assistant install is needed to run it.

## Credits

The portal client is derived from
[`myztillx/mymeter`](https://github.com/myztillx/mymeter) by Samuel
Geist (MIT), via the [`nstefanelli/mymeter`](https://github.com/nstefanelli/mymeter)
`pseg-nj` fork which adds host parameterization, the Okta SAML auth
strategy and the PSE&G data contract. Generally-useful changes are
offered back upstream.

## License

MIT — see [LICENSE](LICENSE).
