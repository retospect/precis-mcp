# Prod Postgres: topology, UTC, backups, disk-full

**When.** Touching the prod DB node's server config, taking a manual backup,
chasing a `unknown PostgreSQL timezone` warning, or prod writes fail with
`DiskFull`. Related: [`prod-db-down-after-reboot`](./prod-db-down-after-reboot.md),
[`migration-deploy-window`](./migration-deploy-window.md).

## Topology

PG 17 (Homebrew) runs **locally on the database host** (`/opt/homebrew/opt/postgresql@17/bin`,
data `/opt/homebrew/var/postgresql@17`, user `deploy`, peer auth over the local
socket). pgbouncer (transaction mode, port 6432) forwards to the local
Postgres. The database host's **default** `pg_dump` is v16 (Intel `/usr/local`) — the
wrong major; always put pg17 first on PATH
(`export PATH=/opt/homebrew/opt/postgresql@17/bin:$PATH`) or `pg_dump` refuses
the v17 server.

## Timezone is UTC throughout

- Symptom that surfaced it: psycopg `unknown PostgreSQL timezone: 'GB'; will
  use UTC` during a briefing-audio publish.
- Cause: `initdb` baked the host zone into the base `postgresql.conf`
  (`timezone` / `log_timezone`); the ansible `conf.d/cluster.conf` override
  (loaded via `include_dir='conf.d'`, so it wins) never set it.
- Fix: `timezone='UTC'` / `log_timezone='UTC'` in
  `deploy/roles/postgres/templates/postgresql.conf.j2`, applied live with
  `pg_reload_conf()` (SIGHUP-reloadable, no restart). Plus a defensive
  `SET TIME ZONE 'UTC'` in `src/precis/store/pool.py::_configure_connection`
  so every pooled session is UTC regardless of server default.
- **pgbouncer stale-TZ gotcha (gr160580).** pgbouncer caches the server's
  startup ParameterStatus for the **life of the process** and advertises it to
  clients; server-connection recycling does not refresh it. A pgbouncer that
  started before the fix still reports the old zone to app clients (cosmetic
  warning) until `RECONNECT` (needs the `deploy` admin md5 password;
  `admin_users=deploy`) or a restart. Masked by the pool pin.
- Config drift: live pgbouncer runs `/usr/local/etc/pgbouncer/pgbouncer.ini`
  while ansible manages `/opt/homebrew/etc/pgbouncer.ini` — ansible pgbouncer
  changes are no-ops against the live process.

## Nightly schedule (the database host, UTC)

| time | what |
|------|------|
| 03:00 | `daily-update-reboot.sh` (root cron, ansible-managed): OS updates → graceful PG drain → reboot. The nightly fleet-wide `PoolTimeout` blips at ~03:02 are this reboot, not the backup. |
| 01:00 | `pg_dump` (`/opt/shared/scripts/pg_backup.sh` from `deploy/roles/backups/templates/pg_backup.sh.j2`; log `/opt/shared/logs/backup-pg.log`). The live slot, and since gr8888552 also the role default (it said 03:30, so an apply would have moved the dump back). 2026-12-09: an ~81 GB dump, NAS archive verified and `backup.last_run_at` stamped at 03:47, so the window now ends 04:30 and `PgBackupNearWindowEnd` warns on a dump finishing within 20 minutes of it. |
| 01:05 | restore-test baseline (`restore_baseline.sh`, only with `restore_baseline_enabled`; the dump's slot plus `restore_baseline_delay_minutes`, just past its snapshot so the counts drift little): read-only counts, tables, ledgers of production beside today's archive on the NAS, for the weekly restore test on a restore host (gr8888390, [`backup-restore-drill`](./backup-restore-drill.md)). The old weekly `restore_test.sh` on this host is off and refused (it restored into the live server; gr807802, gr8888552). |
| daily (NAS) | restic off-site leg: uploads the newest verified archive and the papers set (systemd timer, `restic_nas_oncalendar`). The plaintext `b2 sync` at 04:30 is gone (gr460347). |

Rotation: 90 days NAS, **no local copy**. The nightly dumps into the local
dir, writes the NAS archive under a temp name, verifies it (`zstd -t` and a
full tar listing), renames it into place, tests it once more and then deletes
the local dump dir (`pg_backup_local_keep_verified_only`, default true since
2026-11-22: Reto, "we just want them on the nas", gr750240). The local dump
survives only when the archive step fails; the age prune
(`pg_backup_local_retention_days`, default 2) then reclaims it. Setting the flag
false in host_vars restores the old keep-three-locally behaviour. A dump is
~34 GB (2026-11) and the volume also holds Postgres and the cluster share.
**No migration deploys 00:30–04:30Z or 21:30–23:30Z** (the directory dump) — `pg_dump` blocks `ADD COLUMN`;
see [`migration-deploy-window`](./migration-deploy-window.md).

A same-day re-run is safe: the NAS archive is named by date, but the new one
replaces the old only by a rename after it has verified. If the tar, compress
or either check fails the old archive is untouched, the temp file is removed,
and the new local dump is kept.

The weekly restore test (Mon 06:00Z, `restore_test.sh`) restores the newest
NAS archive by name: it extracts it into a `restore_test_*` scratch dir under
the local backups dir. Before extracting, it checks that the volume has free
25 GB, plus the extracted size (the larger of the recorded last dump size and
the archive size), plus the restored scratch database. The scratch database
lands in PGDATA, which is on the same volume on the database host. It is
budgeted at the live `pg_database_size('precis_prod')` minus the HNSW indexes
(`pg_relation_size` summed over the `hnsw` access method), read at check time.
The restore leaves those indexes out; the rest still counts bloat, so the
figure is an upper bound. If that read fails, the full `pg_database_size` is
budgeted and a `WARN` is logged. If the check is short, or both size reads
fail, the test logs `SKIPPING restore test`, writes the same line to syslog
(`restore-test`) and exits 1. With a ~143 GiB live database, ~50 GB of it the
HNSW index, and a ~35 GB dump, that means about 153 GB free. The index size
is the figure from `restore_test.sh.j2`'s comments, not a measurement; the
guard reads the real one.

After `pg_restore`, the test logs the exact `count(*)` and the seconds taken
for `public.refs`, `public.chunks` and `public.chunk_embeddings` to
`backup-tests.log`. If any is zero or cannot be counted, it logs
`Restore test FAILED.` and exits 1. `chunk_embeddings` is counted without its
HNSW index, because the restore leaves it out, so that count is a sequential
scan of about 48 GB; its duration is unmeasured until the next weekly run
logs it.

Known limit: "verified" means the archive was read back through the database
host's own NAS mount (`zstd -t`, the tar listing, and the recheck before the
local delete). Those reads may be served from the client's cache, not from the
NAS disks, and nothing compares a checksum computed on the NAS side. A
corruption that happens only on the NAS is caught by the weekly restore test
(which now also checks that rows came back) or a drill, not by the nightly.

Off-site: the plaintext `b2 sync` script, its cron and its `b2_sync_enabled`
switch are removed (gr460347); it uploaded the dump tarballs unencrypted. The
only off-site path is the encrypted restic leg on the NAS, installed by
`deploy/roles/backups/tasks/restic_nas.yml` on the `nas_restic_hosts` group: it
adopts the NAS's existing restic env and password files, uploads the newest
verified archive once a day (plus an optional papers set) from a systemd timer,
and has its own age rules. Details, restore and escrow:
[backup-restore-drill](./backup-restore-drill.md), "Restore from the off-site
copy".

The free-space guard is sized to the dump (gr738880): the run needs 25 GB plus
the size of the largest recent dump free: any `precis_prod_*` dir, the last
completed dump's size recorded in `.last_dump_kb` in the local backups dir,
and the newest NAS archive (the last two are what size it once no local dump is
kept). If `du` gives nothing for a local dir it logs `could not read the size`
and skips. If it is short it deletes local
dumps one at a time, oldest first **by name**, re-reading free space after each
(each deletion is logged with the reason in `backup-pg.log`). Only a dump named
`precis_prod_YYYYMMDD_HHMMSS` whose NAS archive
`precis_prod_YYYY-MM-DD.tar.zst` exists and is non-empty may be deleted: the
archive only gets that name after `zstd -t` and a tar listing pass, so it is the
proof the dump was complete (`toc.dat` is not: `pg_dump` writes it before the
data). A dump without an archive is never touched, and the newest archived dump
is always kept. The guard stops if a deletion frees no space (APFS local
snapshots hold the blocks) and then logs
`[ERROR] only <n>GB free ... SKIPPING dump` and exits 1. A run
that finishes with a verified NAS archive also stamps the in-DB backup record
(`app_state` `backup.last_run_at` / `.last_size_bytes` / `.last_kind`
`pg-dump-tar-zst`, the same keys `pg_backup_dir.sh` writes, shown in `/facts`).
The hourly health digest's `backup-stale` condition raises a warn alert, pushed
to the ops channel, when that stamp is older than 36 h
(`PRECIS_COND_BACKUP_STALE_H`), i.e. the nightly was skipped by the guard or
failed; no record at all is no finding. A run that exits non-zero (pg_dump on
a full disk, the guard's skip, a failed archive/rsync) stamps
`backup.<kind>.failed_at` / `.error` from its EXIT trap instead (kind
`pg-dump-tar-zst` or `pg-dump-dir`): the digest's `backup-failed` condition
raises a warn alert on the next hourly eval — the same morning, where
`backup-stale` alone stayed silent while the other leg kept `last_run_at`
fresh (gr814304, 3 lost nights in 13) — `/facts` shows the FAILED line, and
the leg's next completed run deletes the keys, which auto-closes the alert.
The EXIT trap is armed before any fallible step, and in `pg_backup_dir.sh`
the failure is published while the run still holds its lock — a successor's
completed run can never clear the keys and then have the older run recreate
them behind it. The stamp itself needs Postgres writable — and the volume
these fills IS the data volume, so DiskFull can break the app_state write on
exactly the nights it matters — so each failure also drops
`pg_backup_<leg>.prom` (`precis_pg_backup_failed{leg=...} 1`) into
node_exporter's textfile dir on the system volume: the Prometheus
`PgBackupLegFailed` rule fires via Alertmanager → the ops channel with no DB
in the path, and the leg's next completed run rewrites it to 0. The backups
role provisions that dir (`backup_prom_dir`, defaulting to
`node_exporter_textfile_dir`) writable by the backup user and points the
collector at it — on macOS via `node_exporter.args`, on Linux via the
`/etc/default` ARGS render for the `data` group — and a missing or
unwritable dir costs a `[WARN]` line every run rather than silence. The
completed run's failure-key `DELETE` is its own statement, so a failed stamp
cannot leave the alert open after a good night. The last hop has its own
DB-free fallback: the Alertmanager receiver queues each alert group through
`queue_ops_message` — a Postgres write — so when that fails (again, exactly
the full-volume nights) it drops the group as `<key>.json` on the shared
ops-alert spool (`<papers>/ops-alert-spool`, sibling of the papers inbox on
the share every node mounts; `PRECIS_OPS_SPOOL_DIR` on both sides, derived
from `PRECIS_UPLOAD_STAGING` when unset). The receiver can start during a
database outage and retries DB setup on later webhooks. The monitoring role
provisions the spool with the receiver as owner and the Discord bridge's
pinned group. The bridge posts only drops matching its configured
`PRECIS_OPS_ALERT_TARGET`, and drains the spool when both the bridge and
the share are available. The DB
node runs no precis worker, so `disk_check` does not watch it; the Prometheus
`HighDiskUsage` (85%) and `DiskNearlyFull` (93%) rules are the only disk alert
on that volume.

## Backup traps and recipes

- The nightly dump was **dead for weeks** (last good ~Jun 8) because cron's
  minimal PATH lacks the Homebrew pg17 bin dir (`pg_dump: command not found`),
  and the script still named a renamed-away database. Fixed in the template
  (export pg17 PATH; `-d precis_prod`), deployed with
  `ansible-playbook playbooks/11-backups.yml`. A cron script on a Mac needs an
  explicit PATH.
- `playbooks/02-postgres.yml` goes RED on its DB-management tasks (wrong `/tmp`
  socket, gr160582) but the config half applies.
- **Manual on-demand backup**, on the database host with pg17 on PATH:

      pg_dump -U deploy -d precis_prod -Fc -Z6 \
        -f /opt/shared/backups/postgres/precis_prod_manual_<ts>.dump
      pg_restore --list /opt/shared/backups/postgres/precis_prod_manual_<ts>.dump

## Disk-full (`DiskFull` stalls all prod writes)

Seen 2026-08-04Z, when backups had no rotation: the dump dir reached 122 GB
(~10 daily dirs of ~12 GB) and filled the database host's volume to 100% → psycopg
`DiskFull` stalled all prod writes for ~1.5 h.

1. **Diagnose first:** prod writes failing / `DiskFull` in a worker log →
   `ssh <db-host> 'df -h /System/Volumes/Data'`.
2. The backups dir is on the database host's **local** volume, **not** the NAS. A 174 GB
   dir named `/opt/nfs` is *also* local and misleadingly named; the real NAS
   mounts under `/opt/nas`. Live PGDATA is a legitimate ~89 GB — don't touch.
3. Mitigation (`deploy` has passwordless sudo on the database host): `rm -rf` the oldest
   `/opt/shared/backups/postgres/precis_prod_<YYYYMMDD>_<HHMMSS>` dirs; keep ~5
   recent plus any manual dump (deleting 4 freed ~50 GB). Since gr750240 no
   local dump is normally kept; one that is there means its archive step
   failed. Delete it only once
   `precis_prod_<YYYY-MM-DD>.tar.zst` for its date exists on the NAS and
   passes `zstd -t`. A `restore_test_*` scratch dir is safe to delete once no
   `restore_test.sh` is running.
4. Durable follow-ups owed (gr191008, beyond the now-live rotation):
   investigate/relocate the 174 GB `/opt/nfs`, logrotate the unrotated worker
   logs (~1.4 GB), a disk-space alert before 100%.

## Verifying a post-deploy change

Judge a serving/deploy change from **steady state**, never the minute after —
the llama-swap reload window right after a bounce reads as
Connection-refused/400 and self-heals. Use **absolute UTC cutoffs** on DB `ts`
(a relative `now()-20min` spanned the pre-deploy window and read as "fix
failed"). Node log timestamps are in the node's local zone (the agent host's are not
UTC) and are repeatedly mis-converted — trust the DB `ts`.
