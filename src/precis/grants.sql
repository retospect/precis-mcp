-- Invoker functions use the caller's table privileges as the boundary:
-- a read-only caller of a write function fails at its first write.
-- Add later module schemas here by name; unlisted schemas get nothing.
-- Reapply after migrations so newly created tables and sequences are covered.
DO $grants$
BEGIN
    IF pg_catalog.to_regnamespace('core') IS NOT NULL THEN
        IF pg_catalog.to_regrole('agent_rw') IS NOT NULL THEN
            GRANT USAGE ON SCHEMA core TO agent_rw;
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA core TO agent_rw;
            GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA core TO agent_rw;
        END IF;
        IF pg_catalog.to_regrole('agent_ro') IS NOT NULL THEN
            GRANT USAGE ON SCHEMA core TO agent_ro;
            GRANT SELECT ON ALL TABLES IN SCHEMA core TO agent_ro;
            GRANT SELECT ON ALL SEQUENCES IN SCHEMA core TO agent_ro;
        END IF;
    END IF;
    IF pg_catalog.to_regnamespace('job') IS NOT NULL THEN
        IF pg_catalog.to_regrole('agent_rw') IS NOT NULL THEN
            GRANT USAGE ON SCHEMA job TO agent_rw;
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA job TO agent_rw;
            GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA job TO agent_rw;
        END IF;
        IF pg_catalog.to_regrole('agent_ro') IS NOT NULL THEN
            GRANT USAGE ON SCHEMA job TO agent_ro;
            GRANT SELECT ON ALL TABLES IN SCHEMA job TO agent_ro;
            GRANT SELECT ON ALL SEQUENCES IN SCHEMA job TO agent_ro;
        END IF;
    END IF;
END
$grants$;
