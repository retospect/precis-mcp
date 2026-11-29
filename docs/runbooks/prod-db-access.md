# Reading (and carefully writing) the prod DB

**When.** You need rows from `precis_prod` — numbers, a diagnosis, a verify
`SELECT`. `scripts/db` and the `precis-dev` container are **local** only.

## The one-liner

    scripts/prod-psql "SELECT count(*) FROM refs;"     # one-shot
    echo "SELECT …" | scripts/prod-psql                # piped SQL
    scripts/prod-psql                                  # interactive

It hops over ssh to a cluster node (default `<db-host>`; `PRECIS_PROD_SSH_HOST=
<agent-host>` overrides, `PRECIS_PROD_PSQL_OPTS="-At"` adds psql flags) and runs
`psql` as `agent_rw` against pgbouncer. The pgbouncer address is resolved from
the gitignored overlay by `scripts/lib/pgb-host.sh::resolve_pgb_host`; never
write a literal in docs or scripts.

By hand (what the wrapper does): ssh lands as `deploy` on the database host (already
authorized for the controller), `psql` is at `/opt/homebrew/bin/psql`, and
`~deploy/.pgpass` is populated by the `pgpass` ansible role.

    ssh <db-host> 'psql -h $PGB_HOST -p 6432 -U agent_rw -d precis_prod -c "SELECT …"'

- Bare `psql -U agent_ro precis_prod` from the deploy shell hits the unix
  socket and fails — you **must** pass `-h <pgbouncer host> -p 6432`.
- Use `agent_rw` for routine reads. `agent_ro` exists but **lacks SELECT on the
  precis tables** (they are owned by `agent_rw`; the default-privileges grant
  did not cover them retroactively) — file a backlog item if it bites.
- Heredocs: escape single quotes the usual way,
  `ssh <db-host> 'psql … <<SQL ... '\''paper'\'' ... SQL'`.
- `scripts/prod-psql` prints production rows into your context — for large
  result sets prefer a digest query (`count`, `group by`) over raw rows.

⚠ **`agent_rw` is write-capable and this is production.** Keep queries
read-only. Mutate only inside `BEGIN … COMMIT` with a verify `SELECT`, or in a
transaction you can `ROLLBACK`. `agent_rw` holds UPDATE on `refs`, INSERT/
DELETE on `ref_tags`, INSERT on `tags` (verified with `has_table_privilege`).
Worked example — unwedge a stalled recurring job by closing its stuck child:
`DELETE` the child's `STATUS:open` ref_tag, `INSERT` the `STATUS:done` tag link
(look the tag id up in `tags`; ids differ per DB), `DELETE` the
`child-failed:<job>` bubble link. Whether a write needs an ask is governed by
`docs/conventions/thresholds.md`. For a write that needs a `precis` CLI verb,
see [`prod-one-off-cli`](./prod-one-off-cli.md).

## Cluster DB layout

- DB `precis_prod`, schema `public` only. Tables: `refs`, `chunks`,
  `chunk_embeddings`, `chunk_summaries`, `links`, **`ref_events`** (it does
  exist on prod; use its `source/event/payload` columns to diagnose chase
  spin-loops), `worker_logs`, `tags`/`ref_tags`, `cluster_*`, …
- Roles: `agent_rw` (read+write, owner of the precis tables), `agent_ro`
  (read-only — broken for the precis tables, above), `precis_system`
  (service principal — workers/agent launchers; member of agent_rw;
  the only role the vault's `infra` class reveals to, migration 0285),
  `precis_ingress` (the web daemon; member of agent_rw; the one role that
  writes `web_users`), `precis_owner` (the owner DSN: owns every object, runs
  DDL and `precis migrate`; never a daemon's login; password on the gateway
  only), `admin` (DDL/grants),
  `cluster_app`, `prometheus_reader`. Defined as `postgres_roles` in the
  overlay's `group_vars/all/main.yml`. (`litellm_app` was dropped 2026-08-06Z
  with the litellm teardown.)
- The db-own cutover (`scripts/db-own-cutover`, built on the db-own tree,
  pending — migrations 0285/0286; rebased 2026-11-06, lands through
  builder-ce) adds three roles: `precis_system` (service principal —
  workers/agent launchers; member of `agent_rw`; the only role the vault's
  `infra` class reveals to), `precis_ingress` (the web daemon; member of
  `agent_rw`; the one role that writes `web_users`), `precis_owner` (the
  owner DSN: owns every object, runs DDL and `precis migrate`; never a
  daemon's login; password on the gateway only). After it: `agent_rw` owns
  nothing, cannot read `vault.*` tables (keys flow through `vault.reveal`),
  cannot write `web_users` or `_migrations`, cannot CREATE; neither it nor
  `agent_ro` reads `web_users.password_hash` (only `precis_ingress`). Vault
  writes are class-gated: `agent_rw` writes api names only; infra names
  (OAuth token, HPC key, mailbox passwords) are written on the owner DSN
  (`precis secret set`, `precis email add`), by `precis_system`, or by the
  web daemon (`precis_ingress`). Runtime DDL — `precis migrate`,
  `precis backfill-embedding-kinds --apply`, `precis pcb` parts bulk
  refresh — runs on the owner DSN
  (`PRECIS_DATABASE_URL=postgresql://precis_owner@…`). The gateway's
  password file holds the owner login for the pooler port and, for
  `precis_prod` only, for the direct Postgres port: the index phases of
  `precis backfill-embedding-kinds --apply` refuse the pooler, so give
  them `--database-url` with the direct port (gr814536). Roster writes
  (`precis users add|passwd|edit|rm|…`) on `precis_ingress`. Both refuse on
  the wrong DSN with that hint. `scripts/db-own-cutover --verify` is the
  canary (read-only, agent_ro).
- Schema changes need DDL rights `agent_rw` lacks: use the `deploy` role
  over the local socket on the database host (after the cutover: the owner DSN)
  ([`migration-deploy-window`](./migration-deploy-window.md)).
- **Dropping a role — check ownership cross-database.** `DROP ROLE` refuses
  while the role owns *any* object in *any* database on the cluster, but
  `\dn` / owns-objects checks only see the DB you are connected to. A role that
  owns nothing in `precis_prod` can still own whole other DBs
  (`pg_database.datdba`) plus their contents — `DROP DATABASE` those first.
  (Bit the `litellm_app` drop: it owned the `openclaw` and `litellm` DBs.)

## Things that don't work — don't retry

- `scripts/db` / `precis-dev` target a **local** pgvector container (db
  `precis`, user `precis`). Numbers from `scripts/db query …` are local only.
- `~/.secrets/pw/PG_*` files (`PG_PRECIS`, `PG_ADMIN`, `PG_READONLY`,
  `PG_UNIQFILES`) are **local-pgvector** role passwords, not cluster
  credentials; the infra regen script deliberately skips `^PG_`. None work
  against prod.
- The controller's autossh tunnels to the database host's pgbouncer/Postgres ports can be
  up while the controller has **no `psql` installed** and the permission
  classifier blocks reading `~/.pgpass`, so the tunnel is no use directly. ssh
  to the database host (above) bypasses both problems.
- A direct prod `Store` from the controller for exports:
  [`local-prod-draft-export`](./local-prod-draft-export.md).

## Reading the prod web UI (the `claude` web user)

The prod web UI is Basic-auth against `web_users`. Reto's ruling
(2026-10-11, gr477803): agents use the existing `claude` web user
(`web_users` id 4, full access — precis-web has no roles). Access is
**read-only by convention: GET only, never POST a form.**

Fetch the password inside a script that never prints, echoes or logs it
(`secret get` writes a vault audit row):

    pw="$(scripts/prod-precis secret get PRECIS_WEB_PASSWORD:claude)"
    curl -u "claude:$pw" "<prod web URL><path>"   # /graph, /eye/<id>, /rules, /builds

The variable keeps the literal out of the command text but `-u` still
leaves it in argv where `ps` can see it; where that matters, give curl a
0600 `mktemp` file instead — `curl --netrc-file <tmp>` or `-K <tmp>` with
`login`/`password` lines — and remove it after.

The host is the Tailscale Serve host (repo-dev memory `me481709`). It
never appears in this repo — the repo is public and
`tests/test_deploy_tree_no_secrets.py` gates tailnet/LAN addresses
tree-wide.
