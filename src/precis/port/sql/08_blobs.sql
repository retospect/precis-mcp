-- Paths are copied verbatim; no file is opened, moved or assumed local.
LOCK TABLE public.chunk_blobs, public.pdfs, public.pdf_locations,
    public.refs, public.revisions IN SHARE MODE;

CREATE VIEW port.pdf_source AS
SELECT p.pdf_sha256, decode(p.pdf_sha256, 'hex') AS hash,
    coalesce(nullif(p.storage_path, ''), l.path) AS path,
    p.size_bytes, p.ingested_at
FROM public.pdfs p LEFT JOIN (
    SELECT DISTINCT ON (pdf_sha256) pdf_sha256, path FROM public.pdf_locations
    WHERE path <> '' ORDER BY pdf_sha256, seen_at DESC, host COLLATE "C", path COLLATE "C"
) l USING(pdf_sha256);

CREATE VIEW port.blob_source AS
SELECT sha256(b.bytes) AS hash, b.bytes, NULL::text AS path,
    octet_length(b.bytes)::bigint AS size, b.mime AS media, b.created_at, 0 AS priority
FROM public.chunk_blobs b JOIN port.piece p ON p.old_id = b.chunk_id WHERE p.new_id IS NOT NULL
UNION ALL
SELECT hash, NULL::bytea, path, size_bytes, 'application/pdf', ingested_at, 1 FROM port.pdf_source;

INSERT INTO core.blob(hash, bytes, path, size, media, created_at)
SELECT DISTINCT ON (hash) hash, bytes, path, size, media, created_at
FROM port.blob_source ORDER BY hash, priority, created_at, media COLLATE "C", path COLLATE "C";

CREATE TABLE port.blob_owner AS
SELECT p.new_id AS record, sha256(b.bytes) AS hash,
    jsonb_strip_nulls(jsonb_build_object('width', b.width, 'height', b.height)) AS fields
FROM public.chunk_blobs b JOIN port.piece p ON p.old_id = b.chunk_id WHERE p.new_id IS NOT NULL
UNION ALL
SELECT r.id, pdf.hash, '{}'::jsonb FROM public.refs t
JOIN core.record r ON r.id = t.ref_id AND t.kind <> 'job'
JOIN port.pdf_source pdf ON pdf.pdf_sha256 = t.pdf_sha256
UNION ALL
SELECT v.new_id, pdf.hash, '{}'::jsonb FROM public.revisions h
JOIN port.version v ON v.source = 'ref_revision' AND v.old_id = h.revision_id
JOIN port.pdf_source pdf ON pdf.pdf_sha256 = h.prev_state->>'pdf_sha256';
CREATE INDEX blob_owner_record_idx ON port.blob_owner(record);

-- Conflicting attachments fail the postcondition and roll back the step.
-- Identical bytes shared by two owners still create just one immutable blob.
WITH owners AS (
    SELECT b.record, decode(min(encode(b.hash, 'hex')), 'hex') AS hash,
        coalesce(jsonb_object_agg(k.key, k.value) FILTER (WHERE k.key IS NOT NULL), '{}'::jsonb) AS fields
    FROM port.blob_owner b LEFT JOIN LATERAL jsonb_each(b.fields) k ON true GROUP BY b.record
), content AS (
    SELECT r.id, o.hash AS blob, nullif(coalesce(r.data, '{}'::jsonb) || o.fields, '{}'::jsonb) AS data
    FROM owners o JOIN core.record r ON r.id = o.record
)
UPDATE core.record r SET blob = c.blob, data = c.data,
    hash = core._record_hash(r.type, r.title, r.text, c.data, c.blob)
FROM content c WHERE r.id = c.id;

-- port:check source_blob_hashes_and_sizes
SELECT b.chunk_id FROM public.chunk_blobs b JOIN port.piece p ON p.old_id = b.chunk_id
WHERE p.new_id IS NOT NULL AND (b.sha256::text IS DISTINCT FROM encode(sha256(b.bytes), 'hex')
    OR b.size_bytes <> octet_length(b.bytes));
-- port:check blob_writer_rules
SELECT hash FROM core.blob WHERE octet_length(hash) <> 32 OR media = '' OR size < 0
    OR (bytes IS NOT NULL) = (path IS NOT NULL) OR path = ''
    OR (bytes IS NOT NULL AND (hash <> sha256(bytes) OR size <> octet_length(bytes)));
-- port:check pdf_pointers_have_metadata
SELECT t.ref_id FROM public.refs t LEFT JOIN port.pdf_source p ON p.pdf_sha256 = t.pdf_sha256
WHERE t.kind <> 'job' AND t.pdf_sha256 IS NOT NULL AND p.hash IS NULL
UNION ALL
SELECT v.new_id FROM public.revisions h
JOIN port.version v ON v.source = 'ref_revision' AND v.old_id = h.revision_id
LEFT JOIN port.pdf_source p ON p.pdf_sha256 = h.prev_state->>'pdf_sha256'
WHERE nullif(h.prev_state->>'pdf_sha256', '') IS NOT NULL AND p.hash IS NULL;
-- port:check blob_counts
SELECT 1 WHERE (SELECT count(*) FROM core.blob) <> (SELECT count(DISTINCT hash) FROM port.blob_source);
-- port:check attachment_conflicts
SELECT record FROM port.blob_owner GROUP BY record HAVING count(DISTINCT hash) > 1;
-- port:check owner_counts_and_references
SELECT o.record FROM port.blob_owner o LEFT JOIN core.record r ON r.id = o.record
LEFT JOIN core.blob b ON b.hash = o.hash WHERE r.blob IS DISTINCT FROM o.hash OR b.hash IS NULL
UNION ALL
SELECT 0 WHERE (SELECT count(*) FROM port.blob_owner) <>
    (SELECT count(*) FROM public.chunk_blobs b JOIN port.piece p ON p.old_id = b.chunk_id WHERE p.new_id IS NOT NULL)
    + (SELECT count(*) FROM public.refs r WHERE kind <> 'job' AND pdf_sha256 IS NOT NULL)
    + (SELECT count(*) FROM public.revisions h JOIN port.version v ON v.source = 'ref_revision' AND v.old_id = h.revision_id
       WHERE nullif(h.prev_state->>'pdf_sha256', '') IS NOT NULL);
-- port:check dimension_conflicts
SELECT o.record FROM port.blob_owner o CROSS JOIN LATERAL jsonb_each(o.fields) k
GROUP BY o.record, k.key HAVING count(DISTINCT k.value) > 1;
-- port:check record_hashes
SELECT id FROM core.record WHERE hash IS DISTINCT FROM core._record_hash(type, title, text, data, blob);
-- port:check no_work
SELECT record FROM port.new_work;
-- port:report
SELECT 'blobs', count(*) FROM core.blob
UNION ALL SELECT 'blob owners', count(DISTINCT record) FROM port.blob_owner
UNION ALL SELECT 'omitted blobs ' || coalesce(r.kind, 'missing'), count(*)
    FROM public.chunk_blobs b LEFT JOIN public.chunks c USING(chunk_id)
    LEFT JOIN public.refs r USING(ref_id) LEFT JOIN port.piece p ON p.old_id = b.chunk_id
    WHERE p.new_id IS NULL GROUP BY r.kind
UNION ALL SELECT 'external PDF paths (not read)', count(*) FROM port.pdf_source;
