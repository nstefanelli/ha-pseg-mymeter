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
why `manifest.json` declares an empty `requirements` list. **Do not add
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
