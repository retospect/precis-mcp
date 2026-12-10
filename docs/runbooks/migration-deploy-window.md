# Shipping a schema-touching change (migration deploy window)

**When.** A ship adds or edits a `src/precis/migrations/*.sql`. This is the
protocol, worked end to end on a column-renaming migration (2026-08-30Z).

A migration is **not** a reason to treat a deploy as risky: apply is
automatic, forward-only, ledger-tracked (`public._migrations`) and idempotent.
The traps are around it.

## How migrations reach prod

`scripts/deploy` / `/go` runs `redeploy-precis.yml`, which **applies pending
migrations automatically** — its migrate-first play
(`deploy/playbooks/07-precis-migrate.yml`) lands the pinned code in the
gateway's MCP venv and runs the `precis_web` task "Apply pending precis DB
migrations" (`deploy/roles/precis_web/tasks/migrate.yml`) over the pgbouncer
DSN *before any play restarts a daemon onto the new code*, so a
shipped-but-unmigrated DB is caught up on the next deploy and no worker boots
against a DB that is behind (r36, gr488897). A failed migration ends the run
there; `scripts/deploy` then leaves `origin/prod` where it was. Default is APPLY
(`precis_migrate_dry_run: false`); preview with `-e precis_migrate_dry_run=true`.
So the correct procedure for a feature with a migration is just a deploy (it
migrates, then bounces every `com.precis.*` daemon —
[`cluster-deploy`](./cluster-deploy.md)); no separate manual step.

**Manual fallback** (migrate without a full redeploy): run the migrate-only
play from the pinned prod checkout ([`host-ops`](./host-ops.md), the `play`
wrapper):

    play playbooks/07-precis-migrate.yml

It installs the pinned code in the gateway's venv and runs `precis migrate`
as `precis_owner`, the same tasks a deploy runs first. Run alone, it restarts
precis-web at its end if the install changed the venv. Preview with
`-e precis_migrate_dry_run=true` (the task then runs `precis migrate
--dry-run`); after the real run the preview reports "nothing to apply". The
database host has no `precis` command, so no migrate can run there
(gr814536).

Other owner-only CLI steps (`precis backfill-embedding-kinds --apply`) run on
the gateway as the deploy user with the owner DSN; raw `psql` against prod
likewise: [`prod-db-access`](./prod-db-access.md).

## ⚠ No-deploy windows: 00:30–04:30 and 21:30–23:30 UTC

`scripts/deploy` reads both windows and their cron slots from
`deploy/roles/backups/defaults/main.yml`. Each window's end is exclusive.
The guard (`scripts/lib/backup-window.sh::backup_window_guard`) gets the
pending migration set from git by looking for new
`src/precis/migrations/*.sql` files relative to `origin/prod`. It treats
an unknown set as a migration deploy.

- A deploy with no pending migration skips the live probe and proceeds,
  with a warning inside either window.
- For a migration deploy, the guard probes `pg_stat_activity` on prod
  (`scripts/prod-psql --ro`). A running `pg_dump` or `pg_basebackup`
  blocks the deploy at any hour (gr511981).
- Outside both windows, a migration deploy proceeds with a clear or
  unavailable probe. Inside either window, it proceeds only with a clear
  probe at or after that window's cron slot (01:00 UTC for the morning dump,
  21:45 UTC for the directory dump). Before the slot or when the probe
  cannot run, the clock window blocks the migration deploy.

Operators can override a refusal with `--ignore-backup-window` after
checking on the DB node that the dump has exited.
`DEPLOY_NOW_UTC=HH:MM` sets the clock to rehearse the guard's message.

The optional nightly reboot of the prod DB node is at 03:00 UTC (`daily-update-reboot.sh`).
The morning `pg_dump --jobs=4` starts at 01:00 UTC (the live slot, gr8888552); with the ~81 GB dump of 2026-12
the run ended (NAS archive verified) at 03:47 UTC. The directory dump starts
at 21:45 UTC and typically takes 60–90 minutes. Both dumps hold
**ACCESS SHARE** locks that can block migration DDL such as
`ALTER TABLE … ADD COLUMN`, which needs **ACCESS EXCLUSIVE**. If a deploy
is already waiting in the migration task, let the dump finish. Aborting
mid-deploy leaves new code installed with migrations unapplied.

*Diagnosis* (the deploy log just goes silent — ansible buffers per task):
`pg_stat_activity` for the waiting pid → `pg_blocking_pids(<pid>)` → blockers
show `application_name='pg_dump'`. `agent_rw` sees
`<insufficient privilege>` for their query text, so confirm from the OS side
with `ps -eo pid,etime,args | grep pg_dump` on the database host. Backup schedule detail:
[`prod-db-backup-and-timezone`](./prod-db-backup-and-timezone.md).

## The window, step by step

1. **Reviewer first** (migrations are a mandatory review), fix findings, then gate.
2. **`scripts/bump <ver>` runs fine from a worktree** (it cds to its own repo
   root; the "run on host" caveat concerns the dev container, not worktrees).
   It needs superuser for `CREATE EXTENSION vector` in a throwaway DB: mint a
   throwaway role on the local stack's Postgres container
   (`CREATE ROLE bumper LOGIN SUPERUSER PASSWORD '<invented>'`), pass it via
   `PRECIS_DATABASE_URL`, drop it after. `pg_dump` 18 against a pg17 server is
   fine (no `\restrict` in output); host `pg_dump` lives at
   `/opt/homebrew/opt/libpq/bin` if not on PATH.
3. **Editing an unshipped migration after the gate ran it:** clear its ledger
   row in the *worktree's own* test-db container (full version string:
   `DELETE FROM public._migrations WHERE version='<NNNN_name>'`), and make the
   migration idempotent (DO-block guards) so re-apply over the already-migrated
   test DB is a no-op.
4. **`ALTER TABLE … RENAME COLUMN` does NOT rename a view's output column** —
   the view needs DROP+CREATE in the same migration. grep views in the
   baseline for the old column before any column rename.
5. **grep `deploy/` and `scripts/` for the old column too** — ansible-embedded
   SQL (e.g. the redeploy drain query) isn't covered by `src/` + `tests/`
   sweeps. The transitional form
   `COALESCE(to_jsonb(r)->>'new', to_jsonb(r)->>'old')` parses on both schemas.
6. **Ship** `scripts/ship --mutate` (full gate). Watch the search-verb 1 KB
   description budget — MCP docstring growth trips `test_token_budget`.
7. **Quiesce:** `ssh <host> 'sudo touch /opt/precis/worker.drain'` on every
   host running workers (the agent host, the sandbox host, the database host, the local-serving node, the second DGX node, the GPU node as
   applicable), then poll `STATUS:running` with a live lease down to 0
   (~2 min). Drain stops **claims** only — heartbeats keep running and can hit
   a renamed column in the migrate→bounce gap (bounded, self-heals).
8. **Deploy:** `scripts/deploy` (background; Monitor the announced
   `.deploy-logs` path; set `PRECIS_CATPATH_DIR` per
   [`cluster-deploy`](./cluster-deploy.md)). The first ansible ping can time out
   on a host right after Tailscale starts — `tailscale ping <host>` warms the
   path; re-run. The playbook removes drain flags only on hosts in the bounce
   play's scope: **clean the database host and the GPU node by hand afterwards.**
9. **MCP image:** `scripts/precis-shell --rebuild true` (threads `GH_TOKEN`
   itself). An exit 1 on the trailing TTY attach is fine — check
   `docker image inspect precis-mcp:dev` Created time. Then `/mcp` reconnect.
   (Image lineages: [`dev-image-rebuild`](./dev-image-rebuild.md).)
10. **Verify:** the `_migrations` ledger on prod; venv `direct_url.json`
    `commit_id` on the agent host (`/opt/precis/venv`; the database host runs no worker —
    decommissioned 2026-08-14Z); the worker log's first claim cycle.
