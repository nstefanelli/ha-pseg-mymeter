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

`aiohttp` and `beautifulsoup4`. **Every third-party import in this tree
must either be declared in `manifest.json` `requirements` or be
guaranteed by Home Assistant core** — re-check on every re-vendor.

## Local modifications

None yet — this is the pristine vendored tree. Fixes follow in
subsequent commits and are recorded here as they land.
