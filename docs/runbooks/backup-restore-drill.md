# Backup restore drill — results and standing blockers

Ledger of prod Postgres restore drills — what each one measured, and what
currently stops one from finishing. The point is a recovery time objective
that is a measured number rather than an assumption. To run a drill, use the
`backup-restore-drill` skill (`.claude/skills/backup-restore-drill/SKILL.md`).

**Current answer to "how long to get back": about 4 h 10 min**, measured
2026-12-09 — 12 min to stage the 81 GB dump from the NAS archive onto a
restore host, 3h43m for `pg_restore`, ~15 min to verify. About 3h30m of it is
one HNSW index build. Budget 5 h.

## Standing blockers

| Blocker | State | Fix |
|---|---|---|
| Restore host cannot read a dump at speed | cleared for hosts that mount the NAS (2026-12-09, ~118 MB/s) | use such a host; the pull key below is only for one without the mount |
| `/mnt/cluster` NFS hangs on the DGX nodes | open | `ls` times out at 60 s; the database host lockd wedge is the candidate |
| DGX nodes cannot pull from Docker Hub | worked around | TLS handshake timeout to registry-1.docker.io; `docker save` on an operator Mac → `docker load` on the node |
| No point-in-time recovery (only nightly dumps) | repo side ready, dark | WAL archiving + weekly base backup: [wal-archiving.md](./wal-archiving.md); the restart and the proof need Reto |
| Restore spends ~3h30m on one HNSW index build | open | the build is mostly serial; `maintenance_work_mem` 4GB and 6 parallel maintenance workers did not shorten it measurably |
| Offsite copy | the plaintext `b2 sync` path is removed from the repo (gr460347); the encrypted restic leg is role-managed (`deploy/roles/backups/tasks/restic_nas.yml`) but **not yet applied by this change** | Reto applies `deploy/playbooks/11-backups.yml` to the `nas_restic_hosts` group, then the first run is checked by hand; see "Restore from the off-site copy" |

## Running a drill: what the restore host needs

- **Archive**: a host that mounts the NAS reads the archive directly. No relay
  through another machine and no pull key.
- **Schedule**: the nightly dump starts at 01:00 UTC on the live database host
  (on 2026-12-09 it finished about 03:47). The role default
  (`pg_backup_cron_hour` / `pg_backup_cron_minute`) is the same 01:00, with
  the deploy no-go window 00:30–04:30 (gr8888552). Keep the drill clear of the
  dump and of the nightly reboot.
- **Extracted dump directory**: `chmod 755` it. `tar` leaves it mode 700, and
  the container's postgres uid cannot read it.
- **Shared memory**: `--shm-size` of at least 48g. With 8g the parallel HNSW
  builds fail with "could not resize shared memory segment".
- **Vector check**: the HNSW index is partial, so the query needs the same
  predicate or it sequential-scans (`<embeddings>` is the prod embeddings
  table):

  ```
  select chunk_id from <embeddings>
  where status = 'ok' and vector is not null
  order by vector <=> (select vector from <embeddings>
                       where status = 'ok' and vector is not null limit 1)
  limit 5;
  ```

- **The old weekly script stays OFF.** `restore_test.sh` restores into the live
  database server. The `backups` role removes its cron line on the database
  host (state absent), and `restore_test_db_node_enabled: true` fails the play
  (gr8888552). The weekly test runs on a restore host instead (below).

## Drill pull access (for a restore host without the NAS mount)

Measured 2026-10-01: 65 min of staging was 21 GB crossing an operator machine outside the cluster
LAN at ~3.4 MB/s. The cluster's own path between the DB node and the drill host
is direct and ~2 ms, so this is a credentials gap, not a bandwidth one. The
repo side ships dark in `deploy/roles/backups`; it activates when the overlay
defines two variables, and **Reto runs the playbook** (agent playbook runs
against the fleet are refused by the permission classifier).

Spec, as provisioned by the role:

- **Direction: the drill host pulls.** The drill runs there, so it initiates. A
  push would mean drill work running on the production DB node.
- **Accounts**: the drill host's `deploy` → the DB node's `deploy`. Sufficient
  and minimal: the dump directories are `deploy`-owned, mode 0700, files 0644
  inside, so root is not needed to read them.
- **Key**: a dedicated passphrase-less keypair generated on the drill host
  (`~deploy/.ssh/id_drill_pull`), not the shared operator key — it grants read
  of entire production dumps and should be revocable on its own. Non-interactive
  by design; no cron depends on it.
- **Overlay variables**: `drill_pull_pubkey` (that key's public half) and
  `drill_pull_from` (the drill host's address). The address lives in the
  gitignored overlay, never in the tree — the repo is public and gated.
- **Scope**: `restrict` + `from=` + a forced command
  (`scripts/drill_pull.sh`), so the key is not a shell. Its whole vocabulary is
  `ls-archives`, `get-archive <precis_prod_YYYY-MM-DD>`, `ls-dumps` and
  `get-dump <precis_prod_YYYYMMDD_HHMMSS>`; every name is shape-checked, so no
  traversal and no reads outside the NAS archive dir and the local dump root.
- **Use the archive verbs.** The nightly keeps no local dump once its NAS
  archive verifies (gr750240), so `ls-dumps` is normally empty. `get-archive`
  streams the NAS `.tar.zst` as stored. The DB node does no decompression, and
  the wire size is about the same because the dump's files are already
  zlib-compressed. The drill host needs `zstd`.

Proof it works, from the drill host as `deploy` — `BatchMode` is the point, so
it fails instead of falling back to a prompt:

```
ssh -o BatchMode=yes <db-node> ls-archives               # → precis_prod_YYYY-MM-DD, newest last
ssh -o BatchMode=yes <db-node> 'get-archive <name>' > <staging dir>/<name>.tar.zst
zstd -tq < <staging dir>/<name>.tar.zst && zstd -dcq < <staging dir>/<name>.tar.zst | tar -x -C <staging dir>
ssh -o BatchMode=yes <db-node> 'get-archive ../etc'      # → must be REFUSED
ssh -o BatchMode=yes <db-node> 'get-dump ../etc'         # → must be REFUSED
```

The REFUSED lines are the ones worth running: a forced command that accepts
them is not restricting anything.

## Restore from the off-site copy

The off-site copy is ONE encrypted restic repository on the NAS's own
off-site backend. The role `backups` (`tasks/restic_nas.yml`, play "Configure
the NAS restic leg" in `11-backups.yml`) manages the leg that fills it. It
**adopts the NAS's existing setup** instead of replacing it:

- It reads the NAS's existing restic env file and the password file that names,
  as they are, and never writes them. The play fails if either is not mode
  0600 or if `restic cat config` does not succeed; it never runs `restic init`.
  It renders an env file itself only if the overlay names a repository and no
  unmanaged file exists.
- The earlier weekly script (`restic-weekly.sh`) is left where it is,
  **unscheduled and superseded**. Do not schedule it again: it uploads the
  newest archive through `ls -t | head -1` under `pipefail`, which can die of
  SIGPIPE (the shape of gr8888459), and its tags overlap with this leg's.
- The role's own pieces: the script `restic-offsite.sh`, a systemd service and
  timer (`precis-restic-offsite.*`, daily, `Persistent=true`) and a log file,
  each carrying the marker `restic_nas_marker`. A file without the marker stops
  the play instead of being replaced.

**Why a systemd timer.** The earlier weekly entry was a crontab line and it
vanished after 15 Nov: the NAS vendor's scheduler most likely rewrites the
crontab. A unit file under the systemd unit directory is not regenerated from
that task list, and a (disabled) `pg_basebackup@.timer` unit already lives on
the NAS. That is an inference, not something measured: the play reads the timer
back after enabling it, and the age rules below page if the stamps stop moving.
After the first apply, look again after the next NAS reboot and the next
vendor firmware update (`systemctl list-timers precis-restic-offsite.timer`).

**Two sets, own tags, stamps and rules**

| set | what | when | tags | stamp | rule (30 h) |
|---|---|---|---|---|---|
| database | the newest verified `precis_prod_<date>.tar.zst` in the NAS archive directory | when it is not the one already uploaded | `pgdump`, `precis-offsite` | `precis-offsite-db-ok` | `NASResticDbOld` |
| papers | the paths in `restic_nas_papers_paths` (overlay; the papers folder and the precis root; older folders only on the owner's word) | once per UTC day | `papers`, `precis-offsite` | `precis-offsite-papers-ok` | `NASResticPapersOld` (when `monitoring_restic_papers`) |

"Verified" means the final name: the nightly job writes the archive under a
temporary name, runs `zstd -t` and a tar listing, and only then renames it, so
the script considers only names of that final shape, and picks the newest by
glob order in the C locale (no pipe to `head`). A night with no new archive
leaves the database stamp unrefreshed and the rule pages the next morning.

**What the older heartbeat rule reads.** `NASResticHeartbeatOld` reads the
`restic-last-ok` file in the backups directory (through the botshome mount,
probed hourly from the monitoring node) and fires when it is over 8 days old.
The new script refreshes that same file, but only after a passing
`restic check --read-data-subset=5%` (at most every 6 days), so the old rule
now means "a sampled check passed within a week". Why it did not page after
15 Nov I cannot tell from the repository: the rule only exists on a monitoring
node that has had playbook 08 applied since, and the probe runs from that
node's cron. Check on the monitoring node that
`precis_nas_restic_last_ok_timestamp_seconds` is exported and large, that the
rule is loaded, and that the probe cron entry exists.

**Retention.** Until now the repository only grows. Each set's snapshots are
thinned with `restic forget --tag <set tag> --group-by host --keep-daily 7
--keep-weekly 8 --keep-monthly 12` (variables in `defaults/main.yml`), limited
to that tag, then `restic prune` at most every 7 days. `--group-by host` is
needed because the archive path changes nightly, which would otherwise make
every snapshot its own group and keep all of them. **The default is a dry run**
(`restic_nas_retention_dry_run: true`): the scheduled runs print what forget
would remove and prune never runs. To read it now: `restic-offsite.sh --dry-run`
on the NAS prints both sets' dry runs and uploads nothing. Set the variable to
false in the overlay only after the owner has read that output. `restic
forget`, dry run included, needs the repository lock, so a by-hand `--dry-run`
while a backup is uploading fails by design; run it between uploads.

**NAS quirks.** The account named `root` is not necessarily uid 0: the role
asserts `id -u` is 0 first, owns its files as numeric 0, and takes
`restic_nas_become` (false when the ssh login is already uid 0). `/var/log` can
be a tmpfs, so the log is under the role's state directory
(`restic_nas_log_file`). `install` there may be a vendor program rather than
coreutils; the role writes files with the template module, so it is unaffected,
but do not use `install` in a by-hand step.

**Follow-up, not built: deduplication.** The archive is one `zstd` stream of a
tar, and a whole-archive compressed stream changes completely every night, so
each run uploads the whole archive (86.5 GB at the time of writing, about 85
minutes at 17 MB/s), and the repository grows by about that much per night
before retention. Two alternatives would deduplicate: an uncompressed `tar` of
the directory dump (each table file is already compressed and stays
byte-identical when the table has not changed), or the directory dump itself.
The role already deploys the directory-dump leg (`pg_backup_dir.sh`, role
setting `pg_backup_dir_enabled`), and the NAS leg here would then snapshot that
fixed directory instead of the newest archive. Proposed only: it needs the
dump leg switched on (the owner's word) and a restore drill of that shape.

**Restore, for the drill cycle.** On the restore host, with the repository
string, the backend key pair and the password from the owner (never in a log, a
gripe or the repo):

```
export RESTIC_REPOSITORY=...  RESTIC_PASSWORD=...  <backend key variables>   # typed, not stored
restic snapshots --tag pgdump                      # newest snapshot id
restic restore <snapshot-id> --target <scratch dir>   # one file: the archive, under its NAS path
zstd -tq < <scratch dir>/<path>/precis_prod_<date>.tar.zst
```

Then continue the normal drill at step 2 of the skill with that archive as the
staged NAS copy: unpack it (`zstd -dc … | tar -x`), restore logically, verify.
Add `check --read-data-subset=5%` first if the repository has not been checked
lately. Record the restic restore time and the archive date in the drill log:
the time to pull the newest archive from the off-site backend is the number the
off-site recovery objective rests on, and nobody has measured it yet.

**Escrow.** The repository password lives in exactly two places: the password
file on the NAS (the one `RESTIC_PASSWORD_FILE` in the env file names; the
path is private, the variable is `restic_nas_password_file` when the role
renders it) and the owner's password manager. If the NAS is lost, the second
copy is the only way to open the repository. Check at each drill that the copy
in the password manager still opens it (`restic cat config` with that
password).

**Other jobs on the NAS.** A disabled `pg_basebackup@.timer` unit exists on the
NAS; this role does not touch it (it belongs with WAL archiving).

**What the overlay must set**: `nas_restic_hosts` (the NAS), `restic_nas_papers_paths`,
`monitoring_restic_papers: true` and, when the owner agrees, 
`restic_nas_retention_dry_run: false`. The env file and password file already
exist on the NAS; the other restic variables stay empty.

## Weekly restore test on a restore host (gr8888390)

The 2026-12-09 drill, automated. It replaces the old `restore_test.sh` on the
database host, which restored into the live server (gr807802): that cron is
now removed by the role and `restore_test_db_node_enabled: true` fails the
play (gr8888552). Nothing here touches `roles/postgres` or the live server.

- **Baseline** (data node, `restore_baseline_enabled`): at the backup window's
  end, `restore_baseline.sh` runs `roles/backups/files/restore_baseline.sql`
  read-only and writes `precis_prod_<date>.baseline.tsv` beside the archive.
- **Test** (`restore_test_hosts`, third play of `11-backups.yml`;
  `restore_host_enabled` starts the systemd timer at `restore_host_oncalendar`):
  `precis-restore-test.sh` refuses a database host (overlay names, a local
  Postgres socket or a 5432/6432 listener; the deploy tasks fail on the same),
  checks Docker, the pinned image and >= 350 GB free, stages the newest
  archive by name, restores into a pgvector container (`--network none`,
  random password, `--shm-size 48g`, throwaway settings, `-j 8`), and checks:
  pg_restore exit 0 and zero error lines; vector version >= the pin and
  production's; exact counts of refs/chunks/core.record/state/blob, restore <=
  production within 2 %; every core/job/vault table; newest ledger rows (a
  row applied after the dump is expected to be missing); zero invalid
  indexes; the cosine query with the partial-index predicate uses
  `chunk_embeddings_vec_hnsw_idx` (full mode); the `core.embedding_memory`
  HNSW index is usable. The EXIT trap always removes the container, pgdata
  (from inside the image) and the scratch dir.
- **Modes**: quick (default) leaves the big HNSW index out via the TOC filter
  (~25 min); the first run of each month builds everything (~4 h 10 min,
  `TimeoutStartSec` 6 h). `--quick`/`--full` force one by hand.
- **Result**: `<state dir>/last-result.tsv` (one `check` line each) and
  `precis_restore_test.prom` in the textfile dir. With
  `monitoring_restore_test` the rules alert on a failed run, no pass in 9
  days, or a restore host without the metric.
- **Rollout** (Reto): apply `11-backups.yml` to the data node with
  `restore_baseline_enabled`; add the restore host to `restore_test_hosts`
  (overlay: archive dir, scratch root, refused host names, calendar), load the
  image, apply `18-node-exporter.yml` and `11-backups.yml` there, run the
  script once by hand, then set `monitoring_restore_test` and apply
  `08-monitoring.yml`.

## Drill log

### 2026-10-01 — attempt 1: did not restore

- **Copy**: NAS `precis_prod_2026-10-01.tar.zst`, 21 GB; dump taken 03:30 UTC,
  finished 04:28 UTC, NAS archive completed 04:31 UTC.
- **Prod baseline** (read-only, 20:4x UTC): PG 17.9; extensions vector 0.8.2,
  pg_trgm 1.6, pgcrypto 1.3, btree_gist 1.7, pg_stat_statements 1.11,
  plpgsql 1.0; `refs` 457,677; `chunks` 4,113,651; `chunk_embeddings`
  reltuples 3,773,829. Newest migrations 0174_taxon_seed (precis) and
  0017_se_optics_channels (precis_se).
- **Stopped before `pg_restore`** on two blockers: no fast path from the dump
  to the local-serving node, and no pullable `pgvector/pgvector:pg17` image.
- **Transfer time, restore time, verify result: none.** Nothing was restored.
- **Teardown confirmed**: scratch directory removed, the local-serving node root volume back
  to 3.1 TB free / 13% used. Reads on the database host and the NAS only; nothing written
  to prod.
- The drill read the B2 log's wrong end and reported `b2: command not found`
  as the live failure. Both strings are in that log: 102 `command not found`
  lines are older history, and the 77 most recent (through 2026-10-01
  04:30 UTC) are `unrecognized arguments: --keepDays --replaceNewer`. The
  binary is installed (`/usr/local/bin/b2` → `/opt/b2/bin/b2`). Read the
  **tail** of that log, and check which error is newest before fixing.
- Incidental: `/opt/shared/backups/postgres/` on the database host also holds 56
  `openclaw_*.sql.gz` files from 2026-04-07 to 2026-05-31. That series stopped
  four months ago and is outside the 7-day prune.

### 2026-10-01 — groundwork after attempt 1

- `pgvector/pgvector:pg17` (linux/arm64, matching the local-serving node's aarch64) mirrored
  onto the local-serving node by `docker save | ssh <serving-node> docker load`, 18 s. The image
  blocker no longer applies to the local-serving node.
- The 2026-10-01 local dump directory (21 GB, 134 files) pre-staged to the local-serving node
  `/var/tmp/restore-drill-20261001/dump` over the operator-Mac relay, file by
  file with size verification so it resumes: **65 min**, 133 copied, 0
  failures. Note this is the **local** copy, not the NAS copy — a drill from it
  proves restorability but not the off-host copy. Restore from the NAS tarball
  on the next attempt. The staged dump is still on the local-serving node, read-only
  throughout; delete it when the next drill supersedes it.

### 2026-10-01 — attempt 2: PASS

The first completed restore. `pg_restore` exited 0 with a **zero-byte error
log**.

- **Copy**: the pre-staged local dump above (dump taken 03:30 UTC).
- **Restore**: `pg_restore -j 8 --no-owner --no-privileges` into a throwaway
  `pgvector/pgvector:pg17` container (PG 17.10; prod is 17.9). Started
  22:22:48Z, finished 00:13:02Z — **real 110m14s**. Restored database 70 GB.
- **Container start to verified: ~1h52m**; verification itself ~3 min.
- **Where the time goes**: the HNSW index `chunk_embeddings_vec_hnsw_idx` on
  3.77 M vectors was the last item running, one `CREATE INDEX` with 3 parallel
  workers, for **1h55m**, at the default 64 MB `maintenance_work_mem`, spent in
  "loading tuples". Raising `maintenance_work_mem` and
  `max_parallel_maintenance_workers` for the restore session is the obvious
  lever and has not been tried.
- **Verify, all green**: extensions match prod exactly (vector 0.8.2, pg_trgm
  1.6, pgcrypto 1.3, btree_gist 1.7, pg_stat_statements 1.11, plpgsql 1.0);
  `refs` 456,492 vs prod 457,677 (−0.26%); `chunks` 4,098,641 vs 4,113,651
  (−0.36%); `chunk_embeddings` reltuples 3,768,936 vs 3,773,829 after a 10 s
  `vacuum analyze` — all below prod and within a day's growth, as a morning
  dump should be.
- **Migrations**: newest per plugin on the restore was precis
  `0172_design_states_occupancy_pose` (applied 2026-09-30 10:59Z). This is
  *correct*, not a gap: prod applied 0173/0174 at 17:53Z and 0175/0176 at
  23:06Z, all after the 03:30Z dump. Checking `applied_at` is what turns an
  apparent discrepancy into a confirmation.
- **Vector search works**: cosine query via the HNSW index, 4.3 ms, Index Scan
  in the plan. (The L2 form sequential-scans in 7.8 s — see the skill's step 5.)
- **Teardown**: container removed, pgdata deleted from inside the image
  (uid 999 mode 700 defeats `rm -rf` as `deploy`), `df -h /` back to 3.1 T
  available / 14% — unchanged from before the drill. Prod was read once,
  read-only, for the `_migrations` cross-check. Nothing ran on the database host or
  the agent host.

### 2026-12-09 — attempt 3: PASS

The first restore of a dump taken after the copy to schema `core`.

- **Copy**: the NAS archive `precis_prod_2026-12-09.tar.zst`, 86.5 GB (81 GB
  dump), taken 01:00 UTC. Read over the restore host's own NAS mount at
  ~118 MB/s, no relay or pull key: stage **12m21s**.
- **Restore**: `pgvector/pgvector:0.8.7-pg17` (PG 17.12, vector 0.8.7),
  `pg_restore -j 8 --no-owner --no-privileges`, `maintenance_work_mem` 4GB,
  `max_parallel_maintenance_workers` 6, shm 48g. The throwaway server also ran
  with `shared_buffers=8GB`, `max_wal_size=64GB` and `fsync`,
  `synchronous_commit`, `full_page_writes` off (drill only, never on prod).
  **222m36s**, exit 0, zero errors. Restored database 226 GB.
- **A first attempt failed** (shm 8g, `maintenance_work_mem` 8GB): 14 HNSW
  builds died with "could not resize shared memory segment". All data and the
  other indexes were fine.
- **Where the time goes**: ~10 min for data and every other index; ~3h30m for
  the single, mostly serial `chunk_embeddings_vec_hnsw_idx` build. The
  memory and parallel-worker lever did not shorten it measurably. Recovery
  time, stage to verified: **about 4h10m**.
- **Verify, green**: extensions equal prod; `public.refs` 846,869,
  `public.chunks` 7,824,990 and `core.blob` 71,669 equal the baseline,
  `core.record` 7,225,741 and `core.state` 8,855,146 just below it; all 70
  tables of `core`, `job` and `vault` present; zero invalid indexes; newest
  ledger entries precis 0386 (2026-12-06), core 25 `tree_vectors`, job 10
  `result_fields`, precis_content 4 (2026-12-07). Vector cosine query with the
  partial-index predicate: Index Scan, 20.7 ms (without it: sequential scan,
  25.8 s).
- **Confirmed against production** (read-only, the same day): the four tables
  whose baseline came from stale statistics match exactly at dump time —
  `vault.events` 1,935,312, `vault.secrets` 46, `core.event` 298, `core.work`
  0. Both migration ledgers match the restore.
- **Vector indexes in `core`**: `core.embedding_memory` has the only embedding
  HNSW index (usable; at 38,817 rows the planner prefers a sequential scan).
  `core.embedding_paper` and the other `core.embedding_*` tables have none.
- **Teardown confirmed**: container, pgdata and dump removed; scratch holds
  only logs.
- **Verdict: PASS.**
