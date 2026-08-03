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

# --- Config entry data ------------------------------------------------
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"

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

# --- Statistics -------------------------------------------------------
# Monthly gas billing reads must never enter hourly statistics: a whole
# month's CCF would land in a single hourly bucket. Guard on measured
# point spacing, not on the requested interval.
MAX_STATISTICS_SPACING_HOURS: Final = 26

# --- Storage ----------------------------------------------------------
# Cookie jar persistence (helpers.storage.Store). Persisting is safe
# inside HA's single process; the multi-process jar clobbering that
# killed live sessions cannot occur here.
STORAGE_KEY: Final = f"{DOMAIN}.cookies"
STORAGE_VERSION: Final = 1
