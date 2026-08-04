# Vendored library: `pymymeter`

This directory is a vendored copy of the `pymymeter` client, not a
dependency. It ships inside the integration so there is exactly one
place to fix a bug.

| | |
|---|---|
| **Upstream (fork)** | https://github.com/nstefanelli/mymeter |
| **Branch** | `pseg-nj` |
| **Commit vendored** | `6644c79138bce07fbbe3893b2cbf3871a5caf622` |
| **Vendored on** | 2026-08-03 |
| **Original upstream** | https://github.com/myztillx/mymeter (PyPI `mymeter`) |
| **Original author** | Samuel Geist |
| **License** | MIT — see `LICENSE` in this directory (retained verbatim) |

The `pseg-nj` branch exists to open an upstream PR from (base-URL
parameterization + the auth abstraction are generally useful). It is not
a shipped artifact; this vendored copy is what runs.

## Runtime dependencies

`aiohttp` only, which Home Assistant core already provides — which is
why `manifest.json` declares an empty `requirements` list. `auth.py`
also imports `yarl`, which is a hard dependency *of* `aiohttp` and so is
present wherever aiohttp is; it is not a new requirement. **Do not add
one without re-checking:** if a third-party import creeps into this tree
it must either be declared in the manifest or be guaranteed by HA core.

## Local modifications

Everything below is a deliberate divergence from the vendored commit.
Re-apply when re-vendoring.

### 1. BeautifulSoup removed (`parsers.py`)

`beautifulsoup4` was a hard runtime import in `parse_saml_form` and
`parse_service_options`. It is **not** guaranteed present in HA core,
and running a DOM parse over a multi-tens-of-KB SAML page synchronously
on the event loop is a stall risk on a 5,400-entity instance.

Both parse targets are simple enough for targeted regex, so bs4 is gone
entirely rather than being declared as a requirement and shunted into an
executor. Notes on the replacement:

- All tag-body patterns use **possessive quantifiers** (`*+`, Python
  3.11+) so malformed markup cannot cause backtracking blowup. Every
  parse is a linear single pass — cheap enough to stay on the event
  loop.
- `_parse_attrs()` runs `html.unescape` on every attribute value. This
  is load-bearing, not cosmetic: the live Okta auto-submit page returns
  `action="https&#x3a;&#x2f;&#x2f;mysmartenergy.nj.pseg.com&#x2f;saml&#x2f;okta-prod&#x2f;acs"`,
  and a naive regex implementation that skipped unescaping caused a real
  login failure. `tests/test_parsers.py::TestParseSamlForm` pins it.
- `parse_service_options()` scans **start tags only**, never whole
  elements. A whole-element regex would match an enclosing `<div>` first
  and swallow the nested `<li class="setServiceTypeChartButton">` items.

`tests/test_parsers.py` was left byte-for-byte as vendored, so it is
evidence of behavioral parity rather than a rewritten target.

### 2. Timestamps are tz-aware (`pymymeter.py`, `const.py`)

Upstream produced naive datetimes via
`datetime.fromtimestamp(ts / 1000, tz=timezone.utc).replace(tzinfo=None)`
at three sites. HA's recorder rejects naive timestamps outright
(`raise HomeAssistantError("Naive timestamp...")`), so every read was
unusable as a statistic. The `.replace(tzinfo=None)` is gone.

**The timezone *semantics* were deliberately left alone.** Read this
before "fixing" them:

> The portal emits **local wall time stamped as UTC**. Proven by a DST
> cross-check against the live portal (2026-08-03): a June point and a
> December point both land on exactly 00:00 UTC. If those epochs were
> true instants at local midnight they would differ by an hour across
> the DST boundary (04:00 UTC in EDT vs 05:00 UTC in EST). They do not.

So the library returns exactly what the portal sent, as tz-aware UTC.
**Consumers must reinterpret these as local wall time**, not as true
instants — in Home Assistant:

```python
wall = read.start_time.replace(tzinfo=None, minute=0, second=0, microsecond=0)
utc = dt_util.as_utc(wall.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE))
```

That is what `statistics_import.portal_time_to_utc()` does (plus logging
for the two DST edge cases).

Never `dt_util.utc_from_timestamp`, which misfiles every reading by a
day. **Nor `dt_util.start_of_local_day()`**, which this file used to
recommend: it was right at 0.2.0, when the integration imported daily
reads only, but the 0.3.0 default is hourly and flooring to local
midnight would collapse a day's 24 buckets into one. Undoing either
means wiping the whole statistic. `tests/test_timestamps.py` pins both
halves of the library's contract: awareness *and* that the wall-clock
fields are not shifted.

### 3. MFA challenge state survives a wrong passcode (`auth.py`, `parsers.py`, `exceptions.py`)

Upstream cleared `self._challenge` **before** knowing whether verify
succeeded, so a wrong-code retry had nothing to retry against. The
caller's only recourse was to re-run authn — which sends a **new SMS**
and invalidates the code the user is still holding.

`async_complete_mfa()` now clears the challenge only once it is known to
be spent, and the failure modes are distinct:

| Exception | Meaning | Challenge | Caller action |
|---|---|---|---|
| `MfaInvalidPasscode` | wrong code (`E0000068`, or a repeat `MFA_CHALLENGE`) | **kept** | re-prompt, call `async_complete_mfa()` again — no new SMS |
| `MfaChallengeExpired` | dead/invalid `stateToken` (`E0000011`) | cleared | restart `async_start_mfa()`; a new code is sent |
| `AccountLockedOut` | `LOCKED_OUT` status or `E0000069` | cleared | stop; unlock at the IdP |

All three subclass `OktaAuthError` → `InvalidAuth`, so existing broad
handlers keep working. `check_mfa_verify_response()` in `parsers.py`
does the classification; `check_authn_response()` also raises
`AccountLockedOut` for a `LOCKED_OUT` authn result.

Okta occasionally rotates the `stateToken` alongside a rejection, so the
in-flight challenge adopts any `stateToken` present in the response
before the retry.

### 4. `helpers.py` added (new file)

Not upstream. Provides `min_read_spacing()` and `check_import_spacing()`
so the HA layer can refuse to import a series coarser than
`MAX_STATISTICS_SPACING` (26 h).

This exists because the portal caps granularity at what the meter
records and silently ignores the requested interval: PSE&G gas returns
**monthly billing reads** even when daily data is requested. A month's
CCF landing in a single hourly bucket corrupts the Energy dashboard, and
undoing it requires wiping the statistic. The guard measures the spacing
actually returned rather than trusting the interval that was asked for,
and reports a plain-English `reason` so the integration can **fail soft**
— skipping the import and saying why, so enabling gas before its daily
feed exists simply starts working the day the feed appears.

The measurement is `representative_read_spacing()`, the **median** gap.
Not the minimum, which it originally was: a monthly billing series with
one off-cycle pair in it (a meter swap, or an estimated read followed
hours later by the actual one) reports a spacing of a few hours and
sails through. Not the maximum either, which would refuse an otherwise
hourly year over one outage. On an even number of gaps the lower middle
gap is taken rather than the average of the two, so that three daily
reads with one day missing measure as daily rather than as 36 h.
`min_read_spacing()` is still exported and still reported on
`SpacingCheck.min_spacing`, because it is what distinguishes "monthly"
from "monthly with a meter swap in it" on a diagnostic entity.

### 7. `SessionExpired` on the data path (`exceptions.py`, `pymymeter.py`)

`_async_pseg_dashboard_html()` returns `(html, url)` and raises the new
`SessionExpired` when `detect_auth_bounce()` fires. The portal bounces
authenticated requests to a login page, and a session can die *between*
a liveness probe and the pull behind it — in which case the pull used to
fail as a missing `__RequestVerificationToken`, which reads as a portal
bug rather than as "log in again". The HA layer maps `SessionExpired` to
`ConfigEntryAuthFailed` and, because of it, no longer probes at all.

### 8. Malformed ChartData envelopes (`pymymeter.py`)

`_async_get_pseg_points()` checks `isinstance(payload, dict)` before
using it. A body that is valid JSON but not an object (`null`, a bare
list) otherwise reached `.get()` and raised `AttributeError`, which is
not in any caller's except clause.

### 9. Multi-match warning on series selection (`parsers.py`)

`select_meter_series()` still takes the first match, but logs a WARNING
naming every candidate when there is more than one. On a net-metered
solar account the delivered / received / netted series all carry the
meter number, so the first is a guess — and a wrong guess welds the
wrong quantity onto a running total.

### 10. The Okta sessionToken is stripped from `SamlError` (`auth.py`)

When Okta answers the SSO URL without redirecting, `response.url` is
still the requested URL, which carries `?sessionToken=<live credential>`.
That went verbatim into a `SamlError` that consumers log at
WARNING/ERROR. The query is removed with `URL(page_url).with_query(None)`
before interpolation.

### 11. `async_get_cost_reads(start_date=)` (`pymymeter.py`)

Upstream's first parameter is named `start_state`, which is a typo for
`start_date` (its sibling `async_get_usage_reads` uses `start_date`) and
forced an odd keyword at every call site. Renamed.

### 5. Last-ChartData series names exposed (`pymymeter.py`)

`_async_get_pseg_points()` now records `last_series_names` (every named
series the portal returned) and `last_selected_series` (the one the
selection rule took) on the `MyMeter` instance.

Purely additive, and needed by the HA layer for two things. The meter
number in every statistic id is parsed out of the selected series name,
so that a meter swap starts a new series instead of welding a new
meter's readings onto the old meter's running total. And on a
net-metered solar account the portal may expose delivered / received /
netted series — if `select_meter_series()` ever picks the wrong one, the
offered list is the only evidence that would exist. The integration logs
it once per poll and surfaces it on the diagnostic sensors.

### 6. Blocking-I/O warnings documented (`pymymeter.py`)

`cookie_file` / `save_cookies()` and `print_data()` do synchronous file
I/O. They are unchanged but now carry explicit "do not call from an
event loop" docstrings. **The integration must not set `cookie_file`** —
it persists the jar with `homeassistant.helpers.storage.Store` instead.
(The old "never persist cookies" rule came from multi-process jar
clobbering, which cannot happen inside HA's single process.)
