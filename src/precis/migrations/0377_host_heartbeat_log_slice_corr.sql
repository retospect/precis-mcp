-- 0377_host_heartbeat_log_slice_corr.sql
--
-- gr634242 spike-correlation probes on ``host_heartbeat_log``: the
-- per-beat view of the two signals STEWARD's load1 series gets plotted
-- against — ``slices_running`` (run_slice jobs the scheduler holds
-- running on the host or a <host>-<user> builder identity on it) and
-- ``compressor_mb`` (the macOS memory-compressor's footprint in MiB).
-- The latest-snapshot twins ride ``host_heartbeat.meta``
-- (workers/heartbeat.py's _collect_and_upsert), but that UPSERT
-- overwrites each beat — only the append-only log keeps the history
-- the plot needs.
--
-- Shape follows 0232/0295: nullable ``DOUBLE PRECISION``, NULL = "not
-- collected this beat" (the slice-count probe failed or ran with no
-- store; a non-Darwin host for the compressor).
--
-- Forward-only (ADR 0005). Idempotent. Regenerate the baseline snapshot
-- at release time (ADR 0031): `scripts/bump` / `precis db dump-schema`.

BEGIN;

-- The runner sets lock_timeout = 0; bound the DDL wait behind a long
-- reader instead (convention from 0224/0226/0295).
SET LOCAL lock_timeout = '5s';

ALTER TABLE host_heartbeat_log
    ADD COLUMN IF NOT EXISTS slices_running DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS compressor_mb DOUBLE PRECISION;

COMMENT ON COLUMN host_heartbeat_log.slices_running IS
    'run_slice jobs STATUS:running with meta.lease_host = this host or
    a <host>-<user> builder identity on it, at beat time — the
    build-concurrency series gr634242 plots load1 against; NULL when
    the probe could not count.';

COMMENT ON COLUMN host_heartbeat_log.compressor_mb IS
    'macOS memory-compressor footprint in MiB at beat time (vm_stat
    "Pages occupied by compressor" * page size) — the compression-
    thrash arm of gr634242''s differential; NULL off Darwin or
    unmeasured.';

COMMIT;

-- End of 0377_host_heartbeat_log_slice_corr.sql
