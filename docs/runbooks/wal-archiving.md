# WAL archiving and point-in-time recovery

**When.** You are switching WAL archiving on for the production database,
pausing it, checking that it works, or restoring the database to a moment
between two nightly dumps.

**Restore target.** A physical base backup plus WAL restores only on an
Apple-silicon Mac running the same Homebrew Postgres 17; Linux is not a
physical-restore target and restores from the logical dump.

(Why: the database Mac uses libc `en_US.UTF-8` collation in every database and
313 text indexes depend on it; glibc sorts differently and nothing warns, so a
Linux start would serve silently wrong index lookups until a full REINDEX.)

## How it works

- **Archiving.** `archive_command` runs `ssh` over loopback with a dedicated
  key. The server is a LaunchDaemon and macOS denies its children the NAS
  mount; an SSH session reaches it. The key may only run
  `wal_archive_recv.sh` (forced command, `restrict`, `from=` loopback). The
  receiver writes `<nas_root>/backups/postgres/pitr/wal/<file>.zst`.
- **Receiver refusals** (exit 1, Postgres keeps the WAL and retries): no
  sentinel file `pitr/.precis-pitr-sentinel`; the WAL dir on the root device
  or the local data volume (an unmounted mount point); a name that is not a
  WAL, history, backup-history or partial file; a segment that is not
  exactly 16 MiB (`wal_archive_segment_bytes`: a cut ssh stream ends in a
  clean EOF, so this is the only check that catches it) or an empty history,
  backup-history or partial file; an existing file with other content (same
  content exits 0); a failed compress, flush or `zstd -t`; no answer within
  120 s. The stream is spooled locally and sized before anything reaches the
  NAS, so a refused or cut delivery leaves no file and Postgres' retry with
  the whole segment succeeds. Every NAS step runs under the 120 s watchdog in
  its own process group, which is killed whole on the deadline.
- **Base backup.** Weekly, Sunday 06:15 UTC (`pg_basebackup.sh`):
  `pg_basebackup -Ft -X fetch -D -` through zstd into a hidden partial dir
  under `pitr/base/`; verified by `zstd -t`, a full tar listing (backup_label
  and global/pg_control present) and the start segment reaching the WAL
  archive; then renamed to `base_<UTC>` with `VERIFIED` and `start_wal`.
  It connects as a replication client over the local socket: `pg_hba.conf`
  gains `local replication <server user> trust` only once
  `postgres_archive_mode` is defined (without it the rendered file is
  byte-identical). Follow-up, left as is: the verification reads the base
  (about 190 GB) three times over NFS (`zstd -t`, the tar listing, the
  backup_label extraction); one pass could do all three.
- **Expiry** (`wal_expire.sh`, run after each verified base): keeps the two
  newest verified bases; deletes WAL before the older one's start segment
  only if it is also older than 7 days; never deletes timeline history files.
  Fewer than two verified bases: nothing is deleted.
- **Settings.** `conf.d/archive.conf` holds `archive_command`, plus
  `archive_timeout = 300` and `wal_keep_size = 8GB` once
  `postgres_archive_mode` is on (the first switches segments even without
  archiving, the second holds disk), and a change to it reloads Postgres.
  `archive_mode` is the only restart-only setting: it is in
  `cluster.conf` and renders only when the overlay defines
  `postgres_archive_mode`, so `cluster.conf` stays byte-identical until then.

All of it is dark until the overlay sets `wal_archive_enabled: true`.

**NAS only.** The `pitr/` directory is not in the off-site restic set:
point-in-time recovery does not survive losing the NAS. After that, the
off-site copy of the logical dump is the recovery path.

## Turning it on (owner-authorised, in order)

Steps 1 and 2 change nothing in Postgres' behaviour (archive_mode is still
off). Step 4 is the one restart and needs Reto's typed line.

1. **NAS side, by hand.** With the NAS mounted on the database host, as the
   server user: create `pitr/`, `pitr/wal/`, `pitr/base/` under
   `<nas_root>/backups/postgres/`, then the empty sentinel
   `pitr/.precis-pitr-sentinel`. Ansible never creates these: if it did so on
   an unmounted NAS the guard would have a local directory to accept.
2. **Deploy the dark half.** Overlay: `wal_archive_enabled: true`. Run the
   backups play, then the postgres play. Result: the four scripts, the
   loopback key (generated on the host, never in the vault), its
   `authorized_keys` line, the 5-minute metrics cron, and `conf.d/archive.conf`
   with a reload. Check: `SHOW archive_command` shows the ssh line;
   `pending_restart` is false for every setting.
3. **Prove the path as a child of the server**, before any restart. As a
   superuser, push a throwaway file through the same command shape, named
   like a history file so the receiver accepts it:
   `COPY (SELECT 1) TO PROGRAM '/usr/bin/ssh -F /dev/null -i <state>/id_ed25519 -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=<state>/known_hosts <user>@127.0.0.1 FFFFFFFF.history'`.
   It must succeed and `pitr/wal/FFFFFFFF.history.zst` must appear on the
   NAS; delete that file afterwards. A failure here (TCC, sshd `AllowUsers`,
   Remote Login access) is fixed before step 4.
4. **The restart.** Overlay: `postgres_archive_mode: on`. `CHECKPOINT;` then
   run the postgres play: `cluster.conf` gains `archive_mode = on` and the
   role restarts Postgres (30-60 s, assumed); `archive.conf` gains
   `archive_timeout` and `wal_keep_size`, and `pg_hba.conf` gains the
   `local replication` rule for the server user; both are reloads, right
   after the restart (a pg_hba change only ever reloads, and the reload
   handler fails the play on any rejected rule). The MCP server, workers and
   pgbouncer clients reconnect.
5. **Verify.** `SHOW archive_mode` is `on`; `SELECT pg_switch_wal();` then
   `pg_stat_archiver.archived_count` rises, `failed_count` stays 0, the
   segment is on the NAS; the MCP health check is green;
   `pg_wal_archive.prom` in the textfile dir shows `precis_pg_archive_mode 1`.
6. **First base backup**, by hand right away: run `pg_basebackup.sh` as the
   server user (1-2 h, assumed; 140-190 GB on the NAS). Rerun the backups
   play so the weekly cron is installed (it is present only once
   `postgres_archive_mode` is on).
7. **The point-in-time proof** (below).

## The point-in-time proof

Runs on the operator Mac (Apple silicon, Homebrew Postgres 17, never against
production) with about 280 GB free or an external APFS SSD.

**First, the end-to-end test** (minutes, no production data): on the proof
Mac, `PRECIS_PITR_PG_BIN=<Homebrew postgresql@17>/bin uv run pytest
tests/test_deploy_wal_archive_e2e.py`. A throwaway cluster archives through
the rendered receiver, takes a base with the rendered `pg_basebackup.sh`,
has one segment's first delivery cut in half (the receiver must refuse it
and Postgres' retry must archive it), then restores base plus archive to a
time between two markers and checks that only the first is there. It skips
where no Postgres 17 server binaries are given (the gate image has none).

**Then production's own archive:**

1. On production: insert marker A into a scratch table; note time T (UTC);
   `SELECT pg_switch_wal();` a minute later insert marker B;
   `SELECT pg_switch_wal();`. Wait until both segments are archived.
2. Copy the newest verified base and the WAL archive to the proof disk.
3. Extract `base.tar.zst` into an empty data directory (mode 0700). It
   carries production's `conf.d/` (`cluster.conf`: port 5432,
   `archive_mode = on`, socket dir `/tmp`; `archive.conf`: the ssh
   archive_command), which `include_dir` loads AFTER `postgresql.conf`, so
   edits there are overridden. Delete `conf.d/archive.conf`, and put every
   proof setting in `postgresql.auto.conf`, which is read last and wins.
4. `postgresql.auto.conf`, replacing its content: another `port`,
   `unix_socket_directories` to a private dir, `archive_mode = off`,
   `restore_command = '[ -f <copy>/wal/%f.zst ] && zstd -dc < <copy>/wal/%f.zst > %p'`,
   `recovery_target_time = '<T>'`, `recovery_target_action = 'pause'`.
   Create an empty `recovery.signal`. Start it from an SSH or terminal
   session (not launchd).
5. Pass when: marker A is present, marker B is absent,
   `pg_last_xact_replay_timestamp() <= T`, and `bt_index_check` (amcheck) on
   three text indexes reports nothing. Record the copy, replay and check
   durations in `backup-restore-drill.md`.

**For the weekly restore test** (lane weekly-restore-test, not in this
change): add a check that runs the end-to-end test above on the restore Mac
every week and fails the run when it fails or skips, and, once a verified
base exists, steps 2-5 against the newest base with T = the newest archived
segment's time, recording replay time.

## Pausing and rolling back

- **Pause** (reload, no restart): overlay `wal_archive_paused: true`, run the
  postgres play. `archive_command` becomes `/usr/bin/true`; the backlog drains
  at the next checkpoint. The chain is broken from then: resuming needs
  `wal_archive_paused: false` and a new base backup.
- **A failing archive_command never loses WAL**: Postgres keeps every
  unarchived segment. Watch `PgWalBacklog` (20 GB) and `PgWalBacklogCritical`
  (60 GB): at the critical line pause archiving before the disk fills.
- **archive_mode off** waits for the next authorised restart
  (`postgres_archive_mode: off`). Do not unset `wal_archive_enabled` while
  archive_mode is on: the role keeps `archive.conf` in place, because an empty
  `archive_command` with archiving on keeps every WAL file.
- NAS files stay until expiry deletes them.

## Alerts

From `pg_wal_archive.prom` (wal_metrics.sh) and the `pg_backup_<leg>.prom`
drops:

| Rule | Fires when |
|---|---|
| PgWalArchiveFailing | `failed_count` rose in the last 10 min, for 10 min |
| PgWalArchiveStale | segments waiting and nothing archived for 15 min |
| PgWalBacklog / PgWalBacklogCritical | `pg_wal` above 20 GB / 60 GB |
| PgBaseBackupOld | no verified base for 8 days |
| PgWalArchiveSentinelMissing | sentinel not visible (NAS unmounted) |
| PgWalArchiveMetricStale | the metrics file is 15 min old (cron dead, NAS hung) |
| PgWalArchiveMetricDown | the metrics script cannot read Postgres, for 15 min |
| PgBackupLegFailed | legs `pg-basebackup`, `wal-expire` |

Thresholds are first guesses. WAL volume in normal operation is unmeasured
(174 GB/day during the port's bulk load, 0.4 GB/day with the scheduler off):
sample `pg_stat_wal.wal_bytes` hourly for 7 days with the scheduler on and
resize the backlog rules and the NAS budget (3 bases + 14 days of WAL).
