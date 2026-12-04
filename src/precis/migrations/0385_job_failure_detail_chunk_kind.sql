-- 0385_job_failure_detail_chunk_kind.sql
--
-- The ``job_failure_detail`` chunk kind: diagnostics written beside a
-- job's failure event (td839260) -- e.g. the partial result of an
-- interrupted run_slice session that posts no handoff. is_card FALSE:
-- forensics, not a search card (mirrors job_event / run_log).
-- Forward-only (ADR 0005). Idempotent.

BEGIN;

INSERT INTO chunk_kinds (slug, is_card, description) VALUES
    ('job_failure_detail', FALSE,
     'Diagnostics recorded beside a job failure event (a session''s '
     'unposted partial result). Forensics, not search.')
ON CONFLICT (slug) DO NOTHING;

COMMIT;

-- End of 0385_job_failure_detail_chunk_kind.sql
