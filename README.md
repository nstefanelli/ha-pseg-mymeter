# PSE&G MySmartEnergy for Home Assistant

Home Assistant custom integration for **PSE&G New Jersey**'s
[MySmartEnergy](https://mysmartenergy.nj.pseg.com) portal (an Accelerated
Innovations *MyMeter* deployment), fronted by Okta SAML SSO.

It imports your electric and gas usage as **external statistics**, the
same shape the built-in `opower` integration uses — the portal's data is
one to two days delayed, so this is deliberately *not* a live sensor.

> **Status: running in production.** First live import on 2026-08-03
> brought in a year of daily electric reads. The whole test suite is
> offline, so anything not exercised by a live poll is still only as
> good as the captured fixtures behind it.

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
   for the options below.

If you mistype the code, just retype it — no new code is sent and the
one on your phone is still valid.

## Options

| Option | Values | Default | Notes |
|---|---|---|---|
| **Update interval (hours)** | 1–24 | 12 | How often to poll. The source data is one to two days delayed, so more often buys nothing and each poll may cost an SMS. Applied in place — never signs you out. |
| **Services to import** | Electric, Gas | Electric | Gas is importable only once PSE&G publishes daily reads instead of monthly billing reads. Selecting it early is harmless: the import is skipped with a stated reason and starts working by itself. |
| **Also import cost data** | on / off | off | Imports the portal's dollar series as separate statistics, for bill reconciliation. |
| **Data resolution** | Hourly, Daily | Hourly | How fine-grained the readings are. **Changing this clears the affected statistics and re-imports the full window at the new resolution** — see below. |

### Why only hourly and daily

The portal offers 15-minute, 30-minute, hourly, daily, weekly, monthly
and billing intervals. Only two of them are safe or useful:

- **Sub-hourly** data gets re-aggregated into hourly buckets by the
  recorder, because that is what an external statistic *is*. It would
  cost two to four times the fetching for byte-identical stored data.
- **Weekly and coarser** would drop a whole period's kWh or CCF into a
  single hourly bucket — the exact corruption the spacing guard exists
  to refuse, and one that can only be undone by wiping the statistic.

Hourly is the default because it is the finest resolution Home Assistant
can actually keep.

### What happens when you change it

Statistics store a *running sum*, and the import skips everything at or
before the last stored point. So a naive switch to hourly would appear to
do nothing at all until the next new day, and would then weld fine points
onto a year of coarse ones inside one statistic.

Instead, the integration notices the resolution recorded for the stored
data no longer matches the option, and on the next poll it:

1. clears the statistic IDs it owns for the affected services — only the
   ones it is about to rewrite, so a cost series it is not re-importing
   is never deleted with nothing to replace it;
2. re-fetches the **full lookback window — 365 days at either
   resolution** — and re-imports it from a zeroed sum;
3. says so at `INFO` in the log and on the diagnostic sensors'
   `status` / `reason` / `*_rebuilt_statistic_ids` attributes.

A year of hourly reads is ~8,760 rows per meter, which is the shape the
recorder is built for. Fetching a *shorter* hourly window would leave
everything older than it still at daily resolution inside the same
statistic — a permanent granularity seam, which is the defect this whole
mechanism exists to remove. The rebuild is idempotent and safe to repeat:
the source data is always re-fetchable from the portal.

Upgrading from 0.2.x is this same path: 0.2.x always imported daily, so
the new hourly default is detected as a change and the statistic is
rebuilt once. On a fresh install the rebuild finds nothing to clear and
is indistinguishable from an ordinary first import.

**Requesting hourly does not guarantee hourly.** PSE&G gas returns
monthly billing reads whatever interval is asked for. The spacing guard
measures what actually came back, so those are still skipped with a
stated reason — and nothing is cleared on that path, because there is
nothing to put back.

## What you get

Three diagnostic sensors (*Last successful sync*, *Latest data point*,
*Status*) and one external statistic per meter per service:

```
pseg_mymeter:<service>_<meter>_consumption
pseg_mymeter:<service>_<meter>_cost          # only with "import cost" on
```

Alarm on the **age** of the two timestamps or on the *Status* state, not
on availability — see the design note below.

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
  So the wall-clock fields are the signal: strip the tzinfo, floor to
  the hour, reinterpret in HA's own zone, then convert to UTC. That is
  `statistics_import.portal_time_to_utc()`, and it is roughly

  ```python
  wall = read.start_time.replace(tzinfo=None, minute=0, second=0, microsecond=0)
  utc = dt_util.as_utc(wall.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE))
  ```

  Never `dt_util.utc_from_timestamp()`, which misfiles every reading by
  a day. And **not** `dt_util.start_of_local_day()` either: that was
  correct at 0.2.0, when only daily reads were imported, but since 0.3.0
  the default is hourly and flooring to local midnight would collapse 24
  buckets into one. Getting either wrong requires wiping the whole
  statistic to fix.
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
- **The interval you ask for is a request, not a contract.** Every guard
  here measures the spacing of the points that actually arrived. Trusting
  the requested interval is what would let a month of gas into an hourly
  bucket.
- **Changing resolution has to wipe before it writes.** Sum continuity
  makes the import skip anything at or before the last stored point,
  which turns a naive daily→hourly switch into a silent no-op followed by
  a permanent coarse/fine seam. See [Options](#options).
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
  data quietly stops advancing. The honest health signals are the *age*
  of the two timestamps and the *Status* state, e.g. alarm when *Last
  successful sync* is older than a day, when *Latest data point* is
  older than three, or when *Status* is `error`. All three are written
  so those alarms can fire: the sync timestamp only advances on a poll
  that got data, and the data-point timestamp is sticky rather than
  going `unknown` — an `unknown` state has no age.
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
├── state.py               # resolution + newest point of the stored stats
├── sensor.py              # the diagnostic timestamps and status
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
