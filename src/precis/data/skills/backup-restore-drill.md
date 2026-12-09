---
id: backup-restore-drill
family: work
title: precis — prove the prod Postgres backups restore
summary: restore one real nightly dump into a throwaway container on an idle DGX node, verify it against prod, time it and tear it down — so "could we actually restore?" is a measured number with a date on it
answers:
  - how do I test whether the prod Postgres backups actually restore?
  - where are the prod dumps kept and for how long?
  - which host do I run a restore drill on — and which must I never use?
  - what has to be true before I stage a restore drill?
  - how long does a full restore take and what dominates it?
applies-to: prod Postgres backup verification on the cluster
status: active
tags: [troubleshooting]
---

# backup-restore-drill — prove the backups restore

A backup nobody has restored is a hope. This drill restores one real nightly
dump end to end and compares it with prod, so the answer to "how long to get
back, and what would be missing" is a measured number with a date on it.

Host names are not kept in the repo: find them with `search {"t": "memory", "tags": ["SPACE:repo-dev"], "q": "cluster roster hosts"}`.

**Never on the database host** (the prod DB node): its disk filled to 100% once
(2026-08-04) and a 90 GB restore there would do it again. **Not on
the agent-worker host** either: it runs the prod workers and the in-process agent lane and
is memory-fragile. Use an idle DGX node (either one: Docker, ~3 TB free,
121 GB RAM). Never write to prod; the drill only reads the dump files.

## Prerequisites — check these FIRST, they blocked the 2026-10-01 attempt

A drill that discovers these at step 2 wastes an hour. Verify all three before
staging anything:

1. **A fast path from the dump to the restore host.** As of 2026-10-01 the restore host
   has none: the NAS is not mounted there, `ssh <db-host>` from the DGX nodes
   fails (host-key verification, then publickey), and `/mnt/cluster` (NFS from
   the database host) hangs — `ls` times out at 60 s on both DGX nodes
   (`caspar_nfs_lockd_wedge` is the candidate). Relaying through an operator
   Mac (`ssh <db-host> cat | ssh <restore-host> zstd -dc | tar -x`) measured ~3 MB/s, so
   the 21 GB NAS tarball would take ~2 hours. Fix one of: key access
   <restore-host>→<db-host>, the NFS mount, or pre-stage the dump out of band.
2. **The Postgres image, already on the host.** `docker pull <pg17-image>`
   fails on both DGX nodes with a TLS handshake timeout to
   registry-1.docker.io, and neither node caches it — `<pg17-image>` below is
   the Postgres 17 image that bundles the vector extension (its exact Docker
   Hub name is recorded in `deploy/roles/backups/` and the drill runbook).
   Mirror it: `docker save` on the Mac → `docker load` on the restore host.
3. **Scratch space, by its real path.** There is no `/scratch` on the restore host — one
   root NVMe at `/` (3.7 TB). Pick a directory under a volume you have
   confirmed with `df -h`, and create it as `deploy`.

## Where the backups are

| Copy | Location | Kept | Format |
|---|---|---|---|
| Local | the database host `/opt/shared/backups/postgres/precis_prod_<YYYYMMDD>_033000/` | none: staging only | `pg_dump -Fd`, 4 jobs, zlib 6 |
| NAS | `/opt/nas/botshome/backups/postgres/precis_prod_<YYYY-MM-DD>.tar.zst` | 90 days | the directory dump, tar + zstd |
| Offsite | one encrypted restic repository, written daily by the NAS restic leg (role `backups`, systemd timer on the NAS) | 7 daily, 8 weekly, 12 monthly per set once retention is switched on (dry run until then) | restic snapshots of the newest verified `tar.zst` archive, plus a papers set |

No local dump is kept (gr750240, Reto 2026-11-22: "we just want them on the
nas"): `pg_backup.sh.j2` deletes the local dump dir once its NAS archive
verifies. An empty local dir is correct, not a missed backup; a local dump
that is there means that night's archive step failed. The NAS copy is the
restore source, and the drill pull key reads it with `ls-archives` /
`get-archive` (`docs/runbooks/backup-restore-drill.md`).

Schedule: the nightly `pg_dump` cron starts at 01:00 UTC (it took until ~03:47 on 9 Dec
since the copied schema doubled the dump), NAS copy and B2 sync after. A missing night
alerts as `PgBackupArchiveOld` (newest archive over 30 h) or `PgBackupArchiveAbsent`. Don't start a drill copy from the database host inside that window. Config:
`deploy/roles/backups/`. Logs on the database host: `/opt/shared/logs/backup-pg.log`,
`backup-pg-dir.log`; the restic leg logs on the NAS. A drill that only proves
the local copy says nothing about the offsite one. The plaintext `b2 sync` path
is gone (gr460347); the only offsite copy is the restic repository, and it
counts only once `restic check` has passed (alert `NASResticDbOld`). Never
assume it is current: read the `precis-offsite-db-ok` stamp's age.

Prod facts to compare against, measured 2026-10-01 20:4x UTC: server PG 17.9;
extensions vector 0.8.2, pg_trgm 1.6, pgcrypto 1.3, btree_gist 1.7,
pg_stat_statements 1.11, plpgsql 1.0; `refs` 457,677; `chunks` 4,113,651;
the embeddings table reltuples 3,773,829 (~48 GB); PGDATA ~90 GB. Re-read
them at drill time (step 1) — they grow. Table and extension names not
spelled out here are in `docs/reference/schema.md`.

## Steps

Prefer the **NAS copy**: it is the one you would restore from if the database host died.
Every few drills, restore the off-site copy instead
(`docs/runbooks/backup-restore-drill.md`, "Restore from the off-site copy").

1. **Baseline from prod (read-only).** Through `scripts/prod-psql`:
   exact `count(*)` for `refs`, `chunks`; `reltuples` for the embeddings
   table; `select extname, extversion from pg_extension`; the newest applied
   migration from the migration ledger table (see
   `docs/reference/schema.md`). Note the dump's timestamp — prod has moved on
   since, so counts on the restore should be ≤ prod and close.
2. **Stage on the restore host**. Scratch dir
   `/scratch/restore-drill-<YYYYMMDD>` on the big volume. Unpack the NAS
   tarball there (`zstd -dc … | tar -x`), pulled with `get-archive` over the
   drill key. Time it.
3. **Start a throwaway server:** `docker run -d --name restore-drill
   --shm-size=8g -e POSTGRES_PASSWORD=<random> -v <scratch>/pgdata:/var/lib/postgresql/data
   -v <scratch>/dump:/dump:ro <pg17-image>` (must be PG 17 and ship a vector
   extension ≥ prod's version). Bind no host port — use `docker exec`.
4. **Restore:** `createdb precis_restore`; `pg_restore -j 8 --no-owner
   --no-privileges -d precis_restore /dump`, under `time` (`/dump` is the dump
   directory itself when mounted as in step 3 — no subdirectory). Authenticate
   with `docker exec -u postgres`. Errors other than missing roles are
   findings; keep the full log. **Budget ~110 min** (measured 2026-10-01) and
   expect one `CREATE INDEX` to dominate: the HNSW build on ~3.8 M vectors
   took 1h55m of it at the default 64 MB `maintenance_work_mem`. Raising
   `maintenance_work_mem` to several GB and `max_parallel_maintenance_workers`
   for the restore session is the obvious lever — untested, so measure it
   rather than assuming.

## Verify, record, tear down

5. **Verify:** extensions and versions match prod; the counts from step 1
   (restore ≤ prod, within a day's growth); the newest migration **per plugin**
   matches what prod had *at dump time*, not now — a dump taken at 01:00Z predates
   migrations applied later that day, so check `_migrations` on prod with
   `applied_at` before calling a difference a fault; `vacuum analyze`
   completes; and a vector query uses the index:
   `select chunk_id from <embeddings> order by vector <=> (select vector
   from <embeddings> where status='ok' and vector is not null limit 1)
   limit 5`, where `<embeddings>` is the prod embeddings table. Its columns
   are `chunk_id, embedder, vector, status` — there is no `id` or `embedding`.
   The HNSW index is **cosine** (`vector_cosine_ops`, partial on `status='ok'
   AND vector IS NOT NULL`), so `<=>` hits the index (~4 ms) while `<->`
   sequential-scans (~8 s) and proves nothing about it.
6. **Record** in `docs/runbooks/backup-restore-drill.md` §Drill log: date,
   copy used, dump timestamp, transfer time, restore time, verify result,
   anything that broke. A failure is a gripe at `prio=1`.
7. **Tear down:** `docker rm -f restore-drill`, then delete the pgdata dir and
   confirm the space is back (`df -h`). The restored DB holds prod data; it
   must not outlive the drill. **A plain `rm -rf` fails**: pgdata ends up owned
   by uid 999 mode 700, so even `du` is denied to `deploy`. Delete it from
   inside the image instead —
   `docker run --rm --entrypoint find -v <pgdata>:/p <pg17-image> /p
   -mindepth 1 -delete`, then `rmdir` — or use `sudo` where available. Keep a
   pre-staged *dump* directory if one exists: it is read-only throughout and
   costs an hour to re-copy.

## What counts as a pass

Restore exits clean (role-ownership noise aside), every check in step 5
holds, and the total time from "start copy" to "verified" is written down.
That time is the recovery time objective we actually have.

**Last drill: 2026-10-01, PASS.** ~65 min to stage the dump plus 110 min to
restore — about 3 h end to end, with the HNSW build the single biggest term.
Numbers and the standing blockers: `docs/runbooks/backup-restore-drill.md`.

## See also

- [[quiet-output]] — the drill's restore is hours of silence without a watched log.
- [[flow-stages]] — where a drill-finding fix lands in the work pipeline.
- [[precis-gripe-help]] — a failed drill is a gripe at prio=1.
