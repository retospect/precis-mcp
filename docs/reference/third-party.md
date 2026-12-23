# Third-party register — vendored & adapted code

One row per piece of code in `src/` that came from outside this repo:
copied in, ported, or adapted. The repo is public, so licence
obligations live here, not in scattered "Adapted from" sentences.
Runtime deps in `pyproject.toml` are not rows — their licences travel
with the package.

## The gate

`tests/test_third_party_register.py` scans `src/` (skills included) for
the provenance idioms `adapted from` / `vendored from` / `ported from`
(word-bounded — `imported`/`exported`/`reported from` do not match).
Every hit must be either:

- **covered** — a row's *Landed* entry names the file, a directory above
  it (trailing `/`), `path::Symbol`, or `skill:<slug>`; or
- **exempted** — the line or the one above it carries
  `third-party: n/a — <reason>`, for idioms that are not vendoring
  claims: the figure-caption pointer vocabulary in
  `src/precis/taproot/backfill.py`, same-repo ports (the retired classic
  `/drafts` reader, `asa_bot.claude_invoke`), a ported *ruling*.

Each row's *Licence* must sit in the allowlist (Reto 2026-11-11):
`MIT`, `BSD`, `BSD-N-Clause`, `Apache-2.0`, `LGPL-* (dynamic)`, or
`first-party` — our own code crossing a repo boundary; the upstream
licence is noted in parentheses where it matters (catpath is
GPL-3.0-or-later upstream and ours to relicense — a separate decision
when it bites, gr608720). Anything else fails the gate: vendoring
copyleft code is a policy decision, not a drive-by.

*Landed* entries must resolve to a file or dir that exists — a stale row
fails the gate. `tests/` is deliberately out of scope (it carries
parallel vendored suites: `tests/ingest/` ← acatome-\*,
`tests/test_precis_flow.py` ← cfdtest); `src/precis/thermo/` already
self-registers third-party *data* in its own `NOTICE`.

Where the gate runs (td636908 review): the scanner file is not yet named
in `scripts/ship`'s lint lists or `.github/workflows/check.yml`'s lint
job — harness paths a test-only change cannot touch — so its gate tests
are re-exported by `tests/test_deploy_tree_no_secrets.py`, the one
pytest file every lint path executes (ship's `SECRET_SCAN` on every
`--quick`, the gate-fast CONTRACT tier). Drop the re-export once the
harness names the scanner file itself.

## Register

| Piece | Source | Licence | Landed | Date | Notice |
|---|---|---|---|---|---|

The active register is empty. The [LEGACY register](third-party-legacy.md) preserves the notices for files archived with that branch.
