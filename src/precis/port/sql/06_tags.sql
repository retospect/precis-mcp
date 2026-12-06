-- A namespace and each of its values are separate tag things. OPEN/FLAG
-- are source storage sentinels, not namespace names. No writers are called.
LOCK TABLE public.tags, public.ref_tags, public.chunk_tags,
    public.tag_embeddings, public.refs, public.chunks IN SHARE MODE;

CREATE TABLE port.tag_name (
    name text COLLATE "C" PRIMARY KEY,
    namespace text NOT NULL,
    title text NOT NULL,
    new_id bigint NOT NULL UNIQUE,
    created_at timestamptz NOT NULL
);
INSERT INTO port.tag_name(name, namespace, title, new_id, created_at)
SELECT s.name, CASE WHEN strpos(s.name, ':') > 0 THEN split_part(s.name, ':', 1) ELSE '' END,
    CASE WHEN strpos(s.name, ':') > 0 THEN substr(s.name, strpos(s.name, ':') + 1) ELSE s.name END,
    nextval('core.record_id_seq'), min(s.created_at)
FROM port.tag_source AS s GROUP BY s.name ORDER BY s.name;

CREATE TABLE port.tag_namespace (
    namespace text PRIMARY KEY,
    new_id bigint NOT NULL UNIQUE,
    single boolean NOT NULL,
    created_at timestamptz NOT NULL
);
INSERT INTO port.tag_namespace(namespace, new_id, single, created_at)
SELECT n.namespace, coalesce(a.record, nextval('core.record_id_seq')),
    CASE WHEN a.record IS NULL THEN n.namespace IN ('STATUS', 'PRIO', 'alert-state')
         ELSE coalesce(r.data->'single' = 'true'::jsonb, false) END, n.created_at
FROM (SELECT namespace, min(created_at) AS created_at
    FROM port.tag_name WHERE namespace <> '' GROUP BY namespace) n
LEFT JOIN core.alias a ON a.scheme = 'tag' AND a.value = n.namespace || ':'
LEFT JOIN core.record r ON r.id = a.record ORDER BY n.namespace;

INSERT INTO core.record(id, type, title, data, hash, created_at, created_by)
SELECT new_id, 'tag', namespace, jsonb_build_object('single', single),
    core._record_hash('tag', namespace, NULL, jsonb_build_object('single', single), NULL),
    created_at, 'unknown' FROM port.tag_namespace n
WHERE NOT EXISTS (SELECT 1 FROM core.record r WHERE r.id = n.new_id);
INSERT INTO core.record(id, type, parent, title, hash, created_at, created_by)
SELECT t.new_id, 'tag', n.new_id, t.title,
    core._record_hash('tag', t.title, NULL, NULL, NULL), t.created_at, 'unknown'
FROM port.tag_name t LEFT JOIN port.tag_namespace n USING(namespace);

CREATE VIEW port.tag_alias_expected AS
SELECT name AS value, new_id AS record FROM port.tag_name
UNION ALL SELECT namespace || ':', new_id FROM port.tag_namespace;
CREATE VIEW port.tag_alias_collisions AS
SELECT e.value, e.record AS tag_record, a.record AS named_record
FROM port.tag_alias_expected e JOIN core.alias a ON a.scheme = 'tag' AND a.value = e.value
WHERE e.record <> a.record;
INSERT INTO core.alias(scheme, value, record)
SELECT DISTINCT ON (e.value) 'tag', e.value, e.record FROM port.tag_alias_expected e
WHERE NOT EXISTS (SELECT 1 FROM core.alias a WHERE a.scheme = 'tag' AND a.value = e.value)
ORDER BY e.value, e.record;

CREATE TABLE port.tag (
    old_id bigint PRIMARY KEY,
    new_id bigint NOT NULL REFERENCES core.record(id)
);
-- Old merges already repointed both tagging tables and deleted the losing
-- tag. Names shared by OPEN/FLAG resolve to one surviving tag identity here.
INSERT INTO port.tag(old_id, new_id)
SELECT s.old_id, n.new_id FROM port.tag_source s JOIN port.tag_name n USING(name) WHERE s.source = 'tag';

CREATE VIEW port.tag_handle_expected AS
SELECT 'tg' || old_id AS value, new_id AS record FROM port.tag;
CREATE VIEW port.tag_handle_collisions AS
SELECT e.value, e.record AS tag_record, a.record AS named_record
FROM port.tag_handle_expected e JOIN core.alias a ON a.scheme = 'handle' AND a.value = e.value
WHERE e.record <> a.record;
INSERT INTO core.alias(scheme, value, record)
SELECT 'handle', e.value, e.record FROM port.tag_handle_expected e
WHERE NOT EXISTS (SELECT 1 FROM core.alias a WHERE a.scheme = 'handle' AND a.value = e.value);

CREATE VIEW port.tagging_candidate AS
SELECT 'thing'::text AS source, rt.ref_id AS old_id, rt.tag_id AS old_tag,
    r.id AS record, p.new_id AS tag,
    coalesce(nullif(btrim(rt.principal), ''), nullif(btrim(rt.set_by), ''), 'unknown') AS set_by,
    rt.created_at, rt.expires_at, false AS priority
FROM public.ref_tags rt LEFT JOIN core.record r ON r.id = rt.ref_id
LEFT JOIN port.tag p ON p.old_id = rt.tag_id
UNION ALL
SELECT 'piece', ct.chunk_id, ct.tag_id,
    r.id, t.new_id,
    coalesce(nullif(btrim(ct.set_by), ''), 'unknown'), ct.created_at, NULL::timestamptz, false
FROM public.chunk_tags ct LEFT JOIN port.piece p ON p.old_id = ct.chunk_id
LEFT JOIN core.record r ON r.id = p.new_id LEFT JOIN port.tag t ON t.old_id = ct.tag_id
UNION ALL
-- Numeric priority is authoritative over any older PRIO tagging.
SELECT 'priority', old.ref_id, NULL::bigint, r.id, n.new_id,
    port.author(old.meta, old.set_by), old.created_at, NULL::timestamptz, true
FROM port.priority_source old LEFT JOIN core.record r ON r.id = old.ref_id
LEFT JOIN port.tag_name n ON n.name = 'PRIO:' || old.prio;

CREATE VIEW port.tagging_source AS
SELECT s.*, coalesce(x.reason, px.reason, td.reason, pd.reason,
    CASE WHEN s.record IS NULL THEN 'missing_record' END) AS reason
FROM port.tagging_candidate s
LEFT JOIN port.left_out x ON s.source = 'thing' AND x.ref_id = s.old_id
LEFT JOIN port.piece_left_out px ON s.source = 'piece' AND px.old_id = s.old_id
LEFT JOIN port.tag_decision td ON td.source = 'tag' AND td.old_id = s.old_tag
LEFT JOIN port.priority_source priority ON s.source = 'priority' AND priority.ref_id = s.old_id
LEFT JOIN port.tag_decision pd ON pd.source = 'priority' AND pd.name = 'PRIO:' || priority.prio;

INSERT INTO core.actor(slug)
SELECT DISTINCT set_by FROM port.tagging_source ON CONFLICT (slug) DO NOTHING;

CREATE VIEW port.tagging_ranked AS
SELECT s.*, n.namespace, coalesce(ns.single, false) AS single,
    row_number() OVER (PARTITION BY s.record, s.tag
        ORDER BY s.priority DESC, s.created_at DESC, s.source, s.old_id, s.old_tag) AS tag_rank,
    row_number() OVER (PARTITION BY s.record, n.namespace
        ORDER BY s.priority DESC, s.created_at DESC, s.source, s.old_id, s.old_tag, s.tag) AS namespace_rank
FROM port.tagging_source s JOIN port.tag_name n ON n.new_id = s.tag
LEFT JOIN port.tag_namespace ns USING(namespace)
WHERE s.reason IS NULL AND s.record IS NOT NULL;
CREATE VIEW port.tagging_expected AS
SELECT record, tag, namespace, single, set_by, created_at, expires_at FROM port.tagging_ranked
WHERE tag_rank = 1 AND (NOT single OR namespace_rank = 1);
INSERT INTO core.tagging(record, tag, namespace, single, set_by, created_at, expires_at)
SELECT record, tag, namespace, single, set_by, created_at, expires_at FROM port.tagging_expected;

-- Cardinality replacement can remove a name's last carrier. Finish the
-- unused decision before vectors are routed; preinstalled namespaces stay.
UPDATE port.tag_decision d SET reason = 'unused'
FROM port.tag_name n WHERE d.name = n.name AND d.reason IS NULL
AND NOT EXISTS (SELECT 1 FROM core.tagging t WHERE t.tag = n.new_id);
DELETE FROM core.alias a USING port.tag_name n WHERE a.record = n.new_id
AND NOT EXISTS (SELECT 1 FROM core.tagging t WHERE t.tag = n.new_id);
DELETE FROM port.tag p USING port.tag_name n WHERE p.new_id = n.new_id
AND NOT EXISTS (SELECT 1 FROM core.tagging t WHERE t.tag = n.new_id);
DELETE FROM core.record r USING port.tag_name n WHERE r.id = n.new_id
AND NOT EXISTS (SELECT 1 FROM core.tagging t WHERE t.tag = n.new_id);
DELETE FROM port.tag_name n WHERE NOT EXISTS (SELECT 1 FROM core.tagging t WHERE t.tag = n.new_id);
DELETE FROM core.alias a USING port.tag_namespace n WHERE a.record = n.new_id
AND NOT EXISTS (SELECT 1 FROM port.tag_name t WHERE t.namespace = n.namespace)
AND NOT EXISTS (SELECT 1 FROM port.initial_record i WHERE i.id = n.new_id);
DELETE FROM core.record r USING port.tag_namespace n WHERE r.id = n.new_id
AND NOT EXISTS (SELECT 1 FROM port.tag_name t WHERE t.namespace = n.namespace)
AND NOT EXISTS (SELECT 1 FROM port.initial_record i WHERE i.id = n.new_id);
DELETE FROM port.tag_namespace n WHERE NOT EXISTS (SELECT 1 FROM port.tag_name t WHERE t.namespace = n.namespace);

-- port:check tag_names
SELECT name FROM port.tag_name WHERE name = '' OR title = ''
OR (strpos(name, ':') > 0 AND namespace = '');
-- port:check collisions
SELECT value, tag_record, named_record FROM port.tag_alias_collisions ORDER BY value;
-- port:check handle_collisions
SELECT value, tag_record, named_record FROM port.tag_handle_collisions ORDER BY value;
-- port:check tag_map
-- A tag without a usable name is left out only if nothing carried it.
SELECT t.tag_id FROM public.tags t LEFT JOIN port.tag p ON p.old_id = t.tag_id WHERE p.new_id IS NULL
AND (NOT EXISTS (SELECT 1 FROM port.tag_decision d WHERE d.source = 'tag'
        AND d.old_id = t.tag_id AND d.reason IS NOT NULL)
    OR (port.tag_full_name(t.namespace, t.value) IS NULL AND (
        EXISTS (SELECT 1 FROM public.ref_tags rt JOIN port.thing_source r USING(ref_id) WHERE rt.tag_id = t.tag_id)
        OR EXISTS (SELECT 1 FROM public.chunk_tags ct JOIN port.piece p ON p.old_id = ct.chunk_id
            LEFT JOIN port.piece_left_out x ON x.old_id = ct.chunk_id
            WHERE ct.tag_id = t.tag_id AND p.new_id IS NOT NULL AND x.old_id IS NULL))));
-- port:check counts_per_namespace
WITH expected AS (SELECT namespace, count(*) AS n FROM port.tagging_expected GROUP BY namespace),
actual AS (SELECT namespace, count(*) AS n FROM core.tagging GROUP BY namespace)
SELECT coalesce(e.namespace, a.namespace) FROM expected e FULL JOIN actual a USING(namespace)
WHERE e.n IS DISTINCT FROM a.n;
-- port:check tagging_source_coverage
SELECT 1 WHERE (SELECT count(*) FROM port.tagging_source) <>
    (SELECT count(*) FROM public.ref_tags) + (SELECT count(*) FROM public.chunk_tags)
    + (SELECT count(*) FROM port.priority_source);
-- port:check tag_record_counts
SELECT 1 WHERE (SELECT count(*) FROM core.record r WHERE r.type = 'tag') <>
    (SELECT count(*) FROM port.thing_source WHERE kind = 'tag') +
    (SELECT count(*) FROM port.tag_name) + (SELECT count(*) FROM port.tag_namespace) +
    (SELECT count(*) FROM port.initial_record i WHERE NOT EXISTS (
        SELECT 1 FROM port.tag_namespace n WHERE n.new_id = i.id));
-- port:check copied_values
SELECT * FROM port.tagging_expected EXCEPT SELECT record, tag, namespace, single, set_by, created_at, expires_at FROM core.tagging;
-- port:check pointers
SELECT t.record, t.tag FROM core.tagging t LEFT JOIN core.record r ON r.id = t.record
LEFT JOIN core.record tag ON tag.id = t.tag LEFT JOIN core.actor a ON a.slug = t.set_by
WHERE r.id IS NULL OR tag.id IS NULL
OR tag.type <> 'tag' OR tag.root IS NOT NULL OR a.slug IS NULL;
-- port:check namespaces
SELECT t.record, t.tag FROM core.tagging t JOIN core.record tag ON tag.id = t.tag
LEFT JOIN core.record n ON n.id = tag.parent
WHERE t.namespace IS DISTINCT FROM coalesce(n.title, '')
OR t.single IS DISTINCT FROM coalesce(n.data->'single' = 'true'::jsonb, false)
OR (tag.parent IS NOT NULL AND (n.id IS NULL OR n.type <> 'tag' OR n.root IS NOT NULL
    OR n.parent IS NOT NULL OR coalesce(n.title, '') = ''));
-- port:check tag_shape
SELECT n.name FROM port.tag_name n JOIN core.record r ON r.id = n.new_id
LEFT JOIN port.tag_namespace ns USING(namespace)
WHERE r.type <> 'tag' OR r.root IS NOT NULL
OR r.title IS DISTINCT FROM n.title OR r.parent IS DISTINCT FROM ns.new_id;
-- port:check namespace_shape
SELECT n.namespace FROM port.tag_namespace n JOIN core.record r ON r.id = n.new_id
WHERE r.type <> 'tag' OR r.root IS NOT NULL OR r.parent IS NOT NULL
OR r.title IS DISTINCT FROM n.namespace
OR coalesce(r.data->'single' = 'true'::jsonb, false) IS DISTINCT FROM n.single;
-- port:check aliases
SELECT e.value FROM port.tag_alias_expected e LEFT JOIN core.alias a
ON a.scheme = 'tag' AND a.value = e.value AND a.record = e.record WHERE a.record IS NULL
UNION ALL SELECT e.value FROM port.tag_handle_expected e LEFT JOIN core.alias a
ON a.scheme = 'handle' AND a.value = e.value AND a.record = e.record WHERE a.record IS NULL;
-- port:check missing_tags
SELECT source, old_id, old_tag FROM port.tagging_source WHERE tag IS NULL AND reason IS NULL;
-- port:check no_unused_tags
SELECT t.new_id FROM port.tag_name t WHERE NOT EXISTS (SELECT 1 FROM core.tagging s WHERE s.tag = t.new_id);
-- port:check no_retired_records
SELECT id FROM core.record WHERE retired_at IS NOT NULL;
-- port:check single
SELECT record, namespace FROM core.tagging WHERE single GROUP BY record, namespace HAVING count(*) > 1;
-- port:check no_versions
SELECT id FROM core.record WHERE version;
-- port:check hashes
SELECT id FROM core.record WHERE type = 'tag' AND hash IS DISTINCT FROM core._record_hash(type, title, text, data, blob);
-- port:check sequence_floor
SELECT 1 FROM core.record_id_seq WHERE last_value < (SELECT max(id) FROM core.record);
-- port:check no_work_or_events
SELECT record FROM port.new_work UNION ALL SELECT record FROM port.new_event;
-- port:report
SELECT 'tag records ' || namespace, count(*) FROM port.tag_name GROUP BY namespace
UNION ALL SELECT 'tag namespaces', count(*) FROM port.tag_namespace
UNION ALL SELECT 'taggings ' || namespace, count(*) FROM core.tagging GROUP BY namespace
UNION ALL SELECT 'omitted taggings ' || source, count(*) FROM port.tagging_source WHERE record IS NULL GROUP BY source
UNION ALL SELECT 'left out taggings ' || reason || ' ' || source, count(*)
    FROM port.tagging_source WHERE reason IS NOT NULL GROUP BY reason, source
UNION ALL SELECT 'left out tags ' || reason || ' tags', count(*) FROM port.tag_decision
    WHERE source = 'tag' AND reason IS NOT NULL GROUP BY reason
UNION ALL SELECT 'duplicate taggings', count(*) FROM port.tagging_ranked WHERE tag_rank > 1
UNION ALL SELECT 'displaced taggings ' || namespace, count(*) FROM port.tagging_ranked
WHERE single AND tag_rank = 1 AND namespace_rank > 1 GROUP BY namespace
UNION ALL SELECT 'priority taggings', count(*) FROM port.tagging_source WHERE priority
UNION ALL SELECT 'tags left out for an unusable name', count(*) FROM public.tags
    WHERE port.tag_full_name(namespace, value) IS NULL
UNION ALL SELECT 'tags given the tag part unnamed', count(*) FROM public.tags
    WHERE port.tag_full_name(namespace, value) <>
        CASE WHEN namespace IN ('OPEN', 'FLAG') THEN value ELSE namespace || ':' || value END;
