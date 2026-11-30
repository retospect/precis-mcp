-- 0380_memory_retirement_queue.sql
-- Record the transition in the same transaction, including direct SQL and
-- cascades. The worker does the corpus scan after commit.

BEGIN;

CREATE TABLE IF NOT EXISTS memory_retirement_queue (
    ref_id bigint PRIMARY KEY REFERENCES refs (ref_id) ON DELETE CASCADE,
    retired_at timestamptz NOT NULL
);

CREATE OR REPLACE FUNCTION queue_memory_retirement()
    RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    INSERT INTO memory_retirement_queue (ref_id, retired_at)
    VALUES (NEW.ref_id, NEW.retired_at)
    ON CONFLICT (ref_id) DO UPDATE SET retired_at = EXCLUDED.retired_at;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS refs_queue_memory_retirement ON refs;

CREATE TRIGGER refs_queue_memory_retirement
    AFTER UPDATE OF retired_at ON refs
    FOR EACH ROW
    WHEN (OLD.retired_at IS NULL AND NEW.retired_at IS NOT NULL)
    EXECUTE FUNCTION queue_memory_retirement();

COMMIT;
