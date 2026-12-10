-- precis restore-test baseline (roles/backups, gr8888390).
--
-- One fact per line, tab-separated, first field the kind:
--   taken_at  <UTC timestamp>
--   vector    <extversion of the vector extension>
--   count     <schema.table>  <exact row count>
--   table     <schema.table>            (every table of core, job, vault)
--   ledger    <ledger>  <plugin/module>  <newest version>  <its applied_at, UTC>
--
-- The SAME file runs twice: on production right after the nightly dump
-- (restore_baseline.sh on the data node, beside the archive on the NAS) and on
-- the restored copy (restore_host_test.sh, inside the throwaway container).
-- The restore host compares the two outputs line kind by line kind, so a
-- change here changes both sides at once. Read-only: plain SELECTs, no
-- session settings. Run with psql -X -At -v ON_ERROR_STOP=1.
SELECT concat_ws(E'\t', 'taken_at', to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
UNION ALL
SELECT concat_ws(E'\t', 'vector', extversion) FROM pg_extension WHERE extname = 'vector'
UNION ALL
SELECT concat_ws(E'\t', 'count', 'public.refs', (SELECT count(*) FROM public.refs)::text)
UNION ALL
SELECT concat_ws(E'\t', 'count', 'public.chunks', (SELECT count(*) FROM public.chunks)::text)
UNION ALL
SELECT concat_ws(E'\t', 'count', 'core.record', (SELECT count(*) FROM core.record)::text)
UNION ALL
SELECT concat_ws(E'\t', 'count', 'core.state', (SELECT count(*) FROM core.state)::text)
UNION ALL
SELECT concat_ws(E'\t', 'count', 'core.blob', (SELECT count(*) FROM core.blob)::text)
UNION ALL
(SELECT concat_ws(E'\t', 'table', n.nspname || '.' || c.relname)
   FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind IN ('r', 'p') AND n.nspname IN ('core', 'job', 'vault')
  ORDER BY n.nspname, c.relname)
UNION ALL
(SELECT DISTINCT ON (plugin)
        concat_ws(E'\t', 'ledger', 'public._migrations', plugin, version,
                  to_char(applied_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
   FROM public._migrations
  ORDER BY plugin, applied_at DESC, version DESC)
UNION ALL
(SELECT DISTINCT ON (module)
        concat_ws(E'\t', 'ledger', 'core.migration', module, version::text,
                  to_char(applied_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
   FROM core.migration
  ORDER BY module, version DESC);
