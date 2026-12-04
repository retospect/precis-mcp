# Runbook — secrets-check (weekly external-credential check)

A **weekly** pass that asks: *does every external API credential the
product relies on still work?* An expired or revoked key otherwise shows up
only when a job fails (`pourbaix_bulk` with `failure_class=config`,
gr496305). `scripts/secrets-check-review` prints `DUE` when the newest dated
line in `~/.cache/precis/secrets-check-review.log` is more than 7 days old; `/whatneedsdoing` surfaces it. The
script only keeps the clock — it never probes anything.

## The pass

1. `scripts/prod-precis secret check`. It runs the `/secrets` page's probes
   (`precis.secret_status._PROBES`: fixed provider endpoints, nothing
   else) against the prod vault and prints one line per registry secret:
   - `ok` — a probe authenticated.
   - `failed` — the provider rejected it; the line carries the HTTP status
     and the provider's key URL.
   - `missing` — not in the vault, env or file. `(optional)` ones need no
     action.
   - `unprobed` — no cheap auth-only check, or the probe was inconclusive
     (timeout, rate limit). Where jobs depend on the secret the line names
     the last succeeded job (`get {"path": "job/get", "id": "<N>"}`); that is evidence the
     key worked then, not a verification.
2. Each `failed` or non-optional `missing` credential becomes one
   `waiting-for:reto` todo (skill `precis-user-queue-help`) carrying the key
   URL from the line. Never paste a value anywhere.
3. `scripts/secrets-check-review --stamp "<ok/failed/unprobed/missing counts, queued todo ids>"`.
   That resets the clock.

## Notes

- The command resolves secrets as the service does: process env first, then
  the vault. Run it through `scripts/prod-precis` from a shell that exports
  no provider keys, or an exported key is the one that gets probed.
- Each vault read writes the usual `vault.reveal` audit row.
- The check never prints, logs or stores a secret value, and adding a probe
  means adding an entry to `_PROBES` with a fixed URL, never a configurable one.
- Registry completeness is a test:
  `tests/precis_web/test_secret_registry_complete.py` fails when the code
  reads a secret name that has no `SecretSpec`.
- The weekly `secret_check` scheduler cadence runs this pass without a human
  and raises one `secret_check` alert per `failed` credential (deduped, and
  auto-resolved when the credential passes again). The manual pass above
  remains the review and todo-filing step.
- The `/secrets` page never probes: it renders the stored status the
  `secret_status` job_type writes to `app_state["secret_check:status"]`
  (per-secret state + check kind + checked time). The `secret_status`
  scheduler cadence (~4h) mints that job; the page's "Check now" button
  mints it on demand (`origin='human'`). Infra-class secrets
  (`svc/infra/*`) are presence-checked only — never probed.
- `KIMI_CODE_API_KEY` is probed since td573681 (the `kimi` group: a
  Bearer GET on the membership endpoint's `/models`) — it was
  presence-only until the kimi_tree lane made it a serving key. The kimi
  key is probed only by the operator's "Check now" on /secrets (and
  `precis secret check`), never by the periodic job while the lane is
  disabled; storing or changing the key does not probe.

## Log

The clock is `~/.cache/precis/secrets-check-review.log` (written by
`scripts/secrets-check-review --stamp "<note>"`); entries before 2026-10-30 are
in git history (`git log -p docs/runbooks/secrets-check.md`).

