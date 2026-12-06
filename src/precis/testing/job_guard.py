"""A test guard that refuses writes of old job rows on a disposable database.

Tests of the job switch install it so that any write of a ``refs`` row of
kind job, or of a STATUS tag on one, raises. It goes when the old job rows
do, after the copy.
"""

from __future__ import annotations

from psycopg import Connection


def refuse_job_row_writes(conn: Connection) -> None:
    """Install the guard's function and its two triggers."""
    conn.execute(
        """
        CREATE FUNCTION job.test_refuse_legacy_job() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_TABLE_NAME = 'refs' THEN
                IF NEW.kind = 'job' OR (TG_OP = 'UPDATE' AND OLD.kind = 'job') THEN
                    RAISE EXCEPTION 'legacy job write refused';
                END IF;
            ELSIF EXISTS (
                SELECT 1 FROM public.refs r JOIN public.tags t ON t.tag_id = NEW.tag_id
                WHERE r.ref_id = NEW.ref_id AND r.kind = 'job' AND t.namespace = 'STATUS'
            ) THEN
                RAISE EXCEPTION 'legacy job STATUS write refused';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER test_refuse_legacy_job BEFORE INSERT OR UPDATE ON public.refs
            FOR EACH ROW EXECUTE FUNCTION job.test_refuse_legacy_job();
        CREATE TRIGGER test_refuse_legacy_job_status BEFORE INSERT OR UPDATE ON public.ref_tags
            FOR EACH ROW EXECUTE FUNCTION job.test_refuse_legacy_job();
        """,
        prepare=False,
    )


def allow_job_row_writes(conn: Connection) -> None:
    """Remove the guard's triggers and function."""
    conn.execute(
        """
        DROP TRIGGER test_refuse_legacy_job_status ON public.ref_tags;
        DROP TRIGGER test_refuse_legacy_job ON public.refs;
        DROP FUNCTION job.test_refuse_legacy_job();
        """,
        prepare=False,
    )
