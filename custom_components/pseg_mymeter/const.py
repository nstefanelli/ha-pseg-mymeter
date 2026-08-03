"""Constants for the PSE&G MySmartEnergy (MyMeter) integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "pseg_mymeter"

# --- Portal endpoints -------------------------------------------------
# The MyMeter deployment PSE&G New Jersey runs (Accelerated Innovations
# platform) and the Okta classic-engine org that fronts it via SAML SSO.
# Both verified live 2026-08-03.
PSEG_HOST: Final = "https://mysmartenergy.nj.pseg.com"
OKTA_HOST: Final = "https://id.myaccount.pseg.com"
SAML_SIGNIN_PATH: Final = "/Saml/okta-prod/SignIn"

# Bare hostname, used for the config entry unique_id (`host:username`).
# Deliberately not PSEG_HOST: a unique_id carrying "https://" is ugly in
# the UI and in diagnostics, and the scheme carries no identity.
PORTAL_HOSTNAME: Final = "mysmartenergy.nj.pseg.com"

# --- Config entry data ------------------------------------------------
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"
# Serialized MyMeter session cookies handed over by the config flow, so
# that setting the integration up does not immediately cost a second SMS
# by throwing away the session the flow just authenticated.
CONF_COOKIES: Final = "cookies"

# --- Options ----------------------------------------------------------
# Poll cadence. The portal is 1-2 days delayed, so sub-hourly polling is
# all cost (each poll may re-login -> a fresh SMS, and repeated hammering
# risks an Okta lockout on a utility SSO account) and no benefit.
CONF_SCAN_INTERVAL_HOURS: Final = "scan_interval_hours"
DEFAULT_SCAN_INTERVAL_HOURS: Final = 12
MIN_SCAN_INTERVAL_HOURS: Final = 1
MAX_SCAN_INTERVAL_HOURS: Final = 24

# Which fuels to import. Electric works today; gas only returns monthly
# billing reads until PSE&G's AMI feed reaches MyMeter, so selecting it
# early must fail soft (the spacing guard skips the import and the
# diagnostic sensor says why) rather than error.
CONF_SERVICES: Final = "services"
SERVICE_ELECTRIC: Final = "electric"
SERVICE_GAS: Final = "gas"
DEFAULT_SERVICES: Final = [SERVICE_ELECTRIC]

# Import the portal's dollar series alongside usage, as separate
# statistic IDs (opower cost shape: unit_class=None, no unit).
CONF_IMPORT_COST: Final = "import_cost"
DEFAULT_IMPORT_COST: Final = False

# How far back to ask the portal for on the very first import, and how
# far back to re-ask once a statistic already exists. The overlap on
# subsequent polls is deliberate: the portal revises recent reads, and
# the import path skips anything at or before the last stored point
# anyway, so re-asking costs nothing and closes gaps.
INITIAL_LOOKBACK_DAYS: Final = 365
INCREMENTAL_LOOKBACK_DAYS: Final = 14

# The query window is padded on both ends because the portal's
# unixTimeStart/unixTimeEnd bounds are interpreted in the same
# local-wall-time-as-UTC frame as the data it returns. Padding makes the
# import immune to an off-by-one-day bound rather than relying on the
# process timezone matching the portal's.
QUERY_PADDING_DAYS: Final = 2

# --- Statistics -------------------------------------------------------
# Monthly gas billing reads must never enter hourly statistics: a whole
# month's CCF would land in a single hourly bucket. Guard on measured
# point spacing, not on the requested interval.
MAX_STATISTICS_SPACING_HOURS: Final = 26

STAT_KIND_CONSUMPTION: Final = "consumption"
STAT_KIND_COST: Final = "cost"

# --- Per-service outcome, surfaced on the diagnostic sensors ----------
STATUS_OK: Final = "ok"
STATUS_NO_DATA: Final = "no_data"
STATUS_SKIPPED: Final = "skipped"
STATUS_ERROR: Final = "error"

# --- Storage ----------------------------------------------------------
# Cookie jar persistence (helpers.storage.Store). Persisting is safe
# inside HA's single process; the multi-process jar clobbering that
# killed live sessions cannot occur here.
STORAGE_KEY: Final = f"{DOMAIN}.cookies"
STORAGE_VERSION: Final = 1
