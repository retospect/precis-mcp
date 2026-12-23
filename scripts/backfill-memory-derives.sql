-- Run manually in bounded ranges with psql -v after=<exclusive> -v through=<inclusive>.
-- Only missing work is queued. Leave active leases, failures, and retry times intact.
INSERT INTO core.work (record,artifact)
SELECT r.id,a.artifact FROM core.record r
CROSS JOIN LATERAL (
    SELECT 'vector' AS artifact
    WHERE NOT EXISTS (SELECT FROM core.embedding e WHERE e.record=r.id
                      AND e.of_hash=r.hash AND e.part='body')
    UNION ALL SELECT 'summary'
    WHERE octet_length(r.text)>2048 AND NOT EXISTS
    (SELECT FROM core.summary s WHERE s.record=r.id AND s.of_hash=r.hash AND s.kind='short')
    UNION ALL SELECT 'summary_vector'
    WHERE octet_length(r.text)>2048 AND EXISTS
    (SELECT FROM core.summary s WHERE s.record=r.id AND s.of_hash=r.hash AND s.kind='short')
    AND NOT EXISTS (SELECT FROM core.embedding e WHERE e.record=r.id
                    AND e.of_hash=r.hash AND e.part='summary')
) a WHERE r.id > :after AND r.id <= :through AND r.type IN ('memory','todo')
  AND r.retired_at IS NULL AND NOT r.version
ON CONFLICT DO NOTHING;
